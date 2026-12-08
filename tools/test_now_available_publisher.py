"""Unit tests for tools/now_available_publisher.py."""

from __future__ import annotations

import json
import sys
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if sys.path[0] != REPO_ROOT:
    sys.path.insert(0, REPO_ROOT)

import tools.now_available_publisher as nap

TEST_PLEX_URL = "http://198.51.100.50:32400"
TEST_PLEX_TOKEN = "test-plex-token"
TEST_DISCORD_TOKEN = "test-discord-bot-token"
TEST_WEBHOOK_TOKEN = "test-now-avail-wh-token"
TEST_MACHINE_ID = "acad01ba6287f380e0d7fea9aa7aafc02c23a25e"


class FakeResponse:
    def __init__(
        self,
        payload: Any,
        status_code: int = 200,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ):
        self._payload = payload
        self.status_code = status_code
        self.content = content if content is not None else b""
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHttpClient:
    """In-memory HTTP client simulating Plex + Discord webhook endpoints."""

    def __init__(
        self,
        machine_id: str | None = TEST_MACHINE_ID,
        sections: dict[str, list[dict[str, Any]]] | None = None,
        recently_added: list[dict[str, Any]] | None = None,
        webhooks: list[dict[str, Any]] | None = None,
        thumbs: dict[str, tuple[bytes, int, dict[str, str] | None] | bytes] | None = None,
        transcode_thumbs: dict[str, tuple[bytes, int, dict[str, str] | None] | bytes] | None = None,
        post_status: int = 200,
        patch_status: int = 200,
        identity_status: int = 200,
        recently_added_status: int = 200,
    ):
        self.machine_id = machine_id
        self.sections = sections or {}
        self.recently_added = recently_added or []
        self.webhooks = (
            webhooks
            if webhooks is not None
            else [{"id": nap.NOW_AVAILABLE_WEBHOOK_ID, "token": TEST_WEBHOOK_TOKEN}]
        )
        self.thumbs = thumbs or {}
        self.transcode_thumbs = transcode_thumbs
        self.post_status = post_status
        self.patch_status = patch_status
        self.identity_status = identity_status
        self.recently_added_status = recently_added_status
        self.next_msg_id = 9000
        self.get_calls: list[tuple[str, dict[str, str] | None, dict[str, Any] | None]] = []
        self.post_calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        self.post_multipart_calls: list[tuple[str, dict[str, Any], Any, dict[str, str] | None]] = []
        self.patch_calls: list[tuple[str, dict[str, Any]]] = []
        self.patch_multipart_calls: list[tuple[str, dict[str, Any], Any, dict[str, str] | None]] = []
        self.closed = False

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 15,
    ) -> FakeResponse:
        self.get_calls.append((url, headers, params))
        if url.endswith("/identity"):
            if self.identity_status >= 400 or self.machine_id is None:
                return FakeResponse({}, status_code=max(self.identity_status, 500))
            return FakeResponse({"MediaContainer": {"machineIdentifier": self.machine_id}})
        if "/library/sections/" in url and url.endswith("/all"):
            sec = url.split("/library/sections/", 1)[1].split("/", 1)[0]
            return FakeResponse({"MediaContainer": {"Metadata": self.sections.get(sec, [])}})
        if url.endswith("/library/recentlyAdded"):
            if self.recently_added_status >= 400:
                return FakeResponse({}, status_code=self.recently_added_status)
            return FakeResponse({"MediaContainer": {"Metadata": self.recently_added}})
        if url.endswith("/webhooks"):
            return FakeResponse(self.webhooks)
        parsed = urllib.parse.urlparse(url)
        if parsed.path == "/photo/:/transcode":
            qs = urllib.parse.parse_qs(parsed.query)
            target_thumb = (qs.get("url") or [""])[0]
            lookup = self.transcode_thumbs if self.transcode_thumbs is not None else self.thumbs
            if target_thumb in lookup:
                return self._thumb_response(lookup[target_thumb])
            return FakeResponse({}, status_code=404)
        for thumb_path, spec in self.thumbs.items():
            if url.endswith(thumb_path):
                return self._thumb_response(spec)
        return FakeResponse({}, status_code=404)

    @staticmethod
    def _thumb_response(spec: tuple[bytes, int, dict[str, str] | None] | bytes) -> FakeResponse:
        if isinstance(spec, tuple):
            body_bytes, status_code, resp_headers = spec
            return FakeResponse({}, status_code=status_code, content=body_bytes, headers=resp_headers)
        return FakeResponse({}, status_code=200, content=spec)

    def post(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: Any = None,
        timeout: int = 15,
    ) -> FakeResponse:
        parsed_body = (
            json
            if json is not None
            else (globals()["json"].loads(data["payload_json"]) if data and "payload_json" in data else {})
        )
        self.post_calls.append((url, parsed_body, params))
        if files is not None or data is not None:
            self.post_multipart_calls.append((url, data or {}, files, headers))
        if self.post_status >= 400:
            return FakeResponse({}, status_code=self.post_status)
        self.next_msg_id += 1
        return FakeResponse({"id": str(self.next_msg_id)}, status_code=200)

    def patch(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: Any = None,
        timeout: int = 15,
    ) -> FakeResponse:
        parsed_body = (
            json
            if json is not None
            else (globals()["json"].loads(data["payload_json"]) if data and "payload_json" in data else {})
        )
        self.patch_calls.append((url, parsed_body))
        if files is not None or data is not None:
            self.patch_multipart_calls.append((url, data or {}, files, headers))
        return FakeResponse({}, status_code=self.patch_status)

    def close(self) -> None:
        self.closed = True


def test_get_plex_config_env_secrets_and_fail_soft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in ("PLEX_URL", "PLEX_BASE_URL", "PLEX_TOKEN"):
        monkeypatch.delenv(key, raising=False)

    missing_file = tmp_path / "missing.json"
    assert nap.get_plex_config(missing_file) is None

    env_file = tmp_path / "env.json"
    env_file.write_text(
        json.dumps({"PLEX_BASE_URL": f"{TEST_PLEX_URL}/", "PLEX_TOKEN": TEST_PLEX_TOKEN}),
        encoding="utf-8",
    )
    assert nap.get_plex_config(env_file) == (TEST_PLEX_URL, TEST_PLEX_TOKEN)

    monkeypatch.setenv("PLEX_URL", "http://203.0.113.10:32400/")
    monkeypatch.setenv("PLEX_TOKEN", "env-token")
    assert nap.get_plex_config(env_file) == ("http://203.0.113.10:32400", "env-token")

    corrupt_file = tmp_path / "corrupt.json"
    corrupt_file.write_text("{not-json", encoding="utf-8")
    monkeypatch.delenv("PLEX_URL", raising=False)
    monkeypatch.delenv("PLEX_TOKEN", raising=False)
    assert nap.get_plex_config(corrupt_file) is None


def test_load_and_save_state_atomic_and_corrupt(tmp_path: Path):
    state_file = tmp_path / "nested" / "now_available_state.json"
    initial = nap.load_state(state_file)
    assert initial == {
        "cards": {},
        "plex_recent_watermark_ts": None,
        "published_rating_keys": [],
        "published_show_seasons": [],
    }

    initial["cards"]["movie:123"] = {"message_id": "555", "rating_key": "101"}
    initial["plex_recent_watermark_ts"] = 1700000000.0
    initial["published_rating_keys"].append("101")
    initial["published_show_seasons"].append("200:1")
    nap.save_state(initial, state_file)

    loaded = nap.load_state(state_file)
    assert loaded == initial

    state_file.write_text("{corrupt", encoding="utf-8")
    fallback = nap.load_state(state_file)
    assert fallback["cards"] == {}
    assert fallback["plex_recent_watermark_ts"] is None


@pytest.mark.parametrize(
    ("seasons", "expected"),
    [
        ([], ""),
        ([1], "Season 1"),
        ([1, 2], "Seasons 1-2"),
        ([1, 2, 3], "Seasons 1-3"),
        ([1, 3, 4], "Seasons 1, 3-4"),
        ([4, 1, 3, 1], "Seasons 1, 3-4"),
        ([1, 3, 5], "Seasons 1, 3, 5"),
        ([1, 2, 4, 5, 7], "Seasons 1-2, 4-5, 7"),
    ],
)
def test_format_season_range(seasons: list[int], expected: str):
    assert nap.format_season_range(seasons) == expected


def test_plex_helpers_headers_and_lookup():
    client = FakeHttpClient(
        sections={
            "1": [
                {
                    "ratingKey": "101",
                    "title": "Dune: Part Two",
                    "year": 2024,
                    "Guid": [{"id": "imdb://tt15239678"}, {"id": "tmdb://693134"}],
                },
                {
                    "ratingKey": "102",
                    "title": "Fargo",
                    "year": 1996,
                    "Guid": [],
                },
            ],
            "3": [
                {
                    "ratingKey": "201",
                    "title": "Severance",
                    "year": 2022,
                    "Guid": [{"id": "tvdb://371980"}],
                }
            ],
        }
    )

    mid = nap.fetch_plex_machine_id(client, TEST_PLEX_URL, TEST_PLEX_TOKEN)
    assert mid == TEST_MACHINE_ID
    _, id_headers, _ = client.get_calls[0]
    assert id_headers == {"Accept": "application/json", "X-Plex-Token": TEST_PLEX_TOKEN}

    # Match by TMDB Guid
    m_item = nap.find_plex_item(
        client, TEST_PLEX_URL, TEST_PLEX_TOKEN, "movie", tmdb_id=693134, title="Wrong"
    )
    assert m_item is not None and m_item["ratingKey"] == "101"
    _, sec_headers, sec_params = client.get_calls[-1]
    assert sec_headers == {"Accept": "application/json", "X-Plex-Token": TEST_PLEX_TOKEN}
    assert sec_params == {"includeGuids": 1}

    # Match by TVDB Guid
    tv_item = nap.find_plex_item(
        client, TEST_PLEX_URL, TEST_PLEX_TOKEN, "tv", tvdb_id=371980
    )
    assert tv_item is not None and tv_item["ratingKey"] == "201"

    # Match by normalized title + year
    fallback_item = nap.find_plex_item(
        client, TEST_PLEX_URL, TEST_PLEX_TOKEN, "movie", title="Fargo!", year=1996
    )
    assert fallback_item is not None and fallback_item["ratingKey"] == "102"

    # Fail soft on identity error
    bad_client = FakeHttpClient(identity_status=500)
    assert nap.fetch_plex_machine_id(bad_client, TEST_PLEX_URL, TEST_PLEX_TOKEN) is None


def test_build_now_available_embed_formatting():
    long_desc = "A" * 450
    utc_dt = datetime(2026, 12, 7, 6, 30, tzinfo=UTC)  # 2026-12-06 10:30 PM PT
    plex_url = nap.build_plex_web_url(TEST_MACHINE_ID, "101")
    embed = nap.build_now_available_embed(
        title="Dune: Part Two (2024)",
        description=long_desc,
        plex_web_url=plex_url,
        poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune2.jpg",
        status_note="⏳ Downloading Seasons 2-3",
        now_pt=utc_dt,
    )
    assert embed["title"] == "Dune: Part Two (2024)"
    assert embed["color"] == nap.PLEX_COLOR
    assert len(embed["description"]) == 400
    assert embed["description"].endswith("...")
    assert embed["thumbnail"] == {
        "url": "https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune2.jpg"
    }
    assert embed["fields"] == [
        {"name": "Status", "value": "⏳ Downloading Seasons 2-3", "inline": False},
        {
            "name": "Plex",
            "value": (
                f"[Watch on Plex](https://app.plex.tv/desktop#!/server/{TEST_MACHINE_ID}"
                "/details?key=%2Flibrary%2Fmetadata%2F101)"
            ),
            "inline": True,
        },
    ]
    assert embed["footer"] == {"text": "Now Available on Plex"}

    calibre_embed = nap.build_now_available_embed(
        title="The Creative Act",
        now_pt=utc_dt,
        footer_source="Now Available in Calibre",
    )
    assert calibre_embed["footer"] == {"text": "Now Available in Calibre"}


def test_publish_movie_availability_and_idempotency(tmp_path: Path):
    state_path = tmp_path / "state.json"
    client = FakeHttpClient(
        sections={
            "1": [
                {
                    "ratingKey": "501",
                    "title": "Dune: Part Two",
                    "year": 2024,
                    "Guid": [{"id": "tmdb://693134"}],
                }
            ]
        }
    )
    req_processing = {"id": 1, "type": "movie", "status": 2, "media": {"mediaType": "movie", "tmdbId": 693134, "status": 3}}
    detail = {
        "id": 693134,
        "title": "Dune: Part Two",
        "releaseDate": "2024-03-01",
        "overview": "Paul Atreides unites with Chani and the Fremen.",
        "posterPath": "/dune2.jpg",
    }

    # Not yet available -> noop
    res0 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_processing,
        detail,
        requested_seasons=set(),
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res0["action"] == "noop"
    assert not client.post_calls

    req_avail = {"id": 1, "type": "movie", "status": 2, "media": {"mediaType": "movie", "tmdbId": 693134, "status": 5}}

    # Dry run -> does not POST or write disk state
    dry_res = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_avail,
        detail,
        requested_seasons=set(),
        state_path=state_path,
        dry_run=True,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert dry_res["action"] == "would_post"
    assert not client.post_calls
    assert not state_path.exists()

    # Live POST
    res1 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_avail,
        detail,
        requested_seasons=set(),
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res1["action"] == "posted"
    assert res1["rating_key"] == "501"
    assert len(client.post_calls) == 1
    post_url, post_body, post_params = client.post_calls[0]
    assert f"/webhooks/{nap.NOW_AVAILABLE_WEBHOOK_ID}/{TEST_WEBHOOK_TOKEN}" in post_url
    assert post_params == {"wait": "true"}
    assert post_body["username"] == "Plex"
    assert post_body["avatar_url"] == nap.PLEX_AVATAR_URL
    assert post_body["embeds"][0]["title"] == "Dune: Part Two (2024)"

    saved = nap.load_state(state_path)
    assert "movie:693134" in saved["cards"]
    assert "501" in saved["published_rating_keys"]

    # Second call -> idempotent noop
    res2 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_avail,
        detail,
        requested_seasons=set(),
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res2["action"] == "noop"
    assert res2["reason"] == "already_published"
    assert len(client.post_calls) == 1


def test_publish_tv_progressive_multiseason_post_and_patch(tmp_path: Path):
    state_path = tmp_path / "state.json"
    client = FakeHttpClient(
        sections={
            "3": [
                {
                    "ratingKey": "777",
                    "title": "Severance",
                    "year": 2022,
                    "Guid": [{"id": "tmdb://95396"}, {"id": "tvdb://371980"}],
                }
            ]
        }
    )

    def make_tv_req(season_statuses: dict[int, int]) -> tuple[dict[str, Any], dict[str, Any]]:
        req = {
            "id": 10,
            "type": "tv",
            "status": 2,
            "media": {"mediaType": "tv", "tmdbId": 95396, "tvdbId": 371980, "status": 4},
            "seasons": [{"seasonNumber": sn, "status": st} for sn, st in season_statuses.items()],
        }
        detail = {
            "id": 95396,
            "name": "Severance",
            "firstAirDate": "2022-02-18",
            "overview": "Mark leads a team of office workers.",
            "posterPath": "/sev.jpg",
            "mediaInfo": {
                "tvdbId": 371980,
                "seasons": [{"seasonNumber": sn, "status": st} for sn, st in season_statuses.items()],
            },
        }
        return req, detail

    # Out-of-order: only season 2 ready while [1, 2, 3] requested -> wait for earliest season 1
    req_s2, detail_s2 = make_tv_req({1: 3, 2: 5, 3: 3})
    r0 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_s2,
        detail_s2,
        requested_seasons=None,  # tests fallback to req.get('seasons')
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert r0["action"] == "noop"
    assert r0["reason"] == "waiting_for_earliest_season"
    assert not client.post_calls

    # Season 1 finishes -> initial POST for Season 1 with Status downloading Seasons 2-3
    req_s1, detail_s1 = make_tv_req({1: 5, 2: 3, 3: 3})
    r1 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_s1,
        detail_s1,
        requested_seasons={1, 2, 3},
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert r1["action"] == "posted"
    assert len(client.post_calls) == 1
    msg_id = r1["message_id"]
    embed1 = client.post_calls[0][1]["embeds"][0]
    assert embed1["title"] == "Severance (2022) - Season 1"
    assert embed1["fields"][0] == {
        "name": "Status",
        "value": "⏳ Downloading Seasons 2-3",
        "inline": False,
    }

    # Unchanged state -> noop
    r_same = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_s1,
        detail_s1,
        requested_seasons={1, 2, 3},
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert r_same["action"] == "noop"
    assert not client.patch_calls

    # Season 3 finishes -> PATCH in-place to Seasons 1, 3 and Status Season 2
    req_s13, detail_s13 = make_tv_req({1: 5, 2: 3, 3: 5})
    r2 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_s13,
        detail_s13,
        requested_seasons={1, 2, 3},
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert r2["action"] == "patched"
    assert r2["message_id"] == msg_id
    assert len(client.patch_calls) == 1
    patch_url2, patch_body2 = client.patch_calls[0]
    assert patch_url2.endswith(f"/messages/{msg_id}")
    embed2 = patch_body2["embeds"][0]
    assert embed2["title"] == "Severance (2022) - Seasons 1, 3"
    assert embed2["fields"][0]["value"] == "⏳ Downloading Season 2"

    # Season 2 finishes via Sonarr list[dict] -> PATCH to Seasons 1-3 and clear Status field
    sonarr_list = [
        {
            "id": 42,
            "tvdbId": 371980,
            "tmdbId": 95396,
            "seasons": [
                {"seasonNumber": 2, "statistics": {"episodeFileCount": 10, "episodeCount": 10}},
            ],
        }
    ]
    r3 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_s13,
        detail_s13,
        requested_seasons={1, 2, 3},
        sonarr_series=sonarr_list,
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert r3["action"] == "patched"
    assert len(client.patch_calls) == 2
    embed3 = client.patch_calls[1][1]["embeds"][0]
    assert embed3["title"] == "Severance (2022) - Seasons 1-3"
    field_names3 = [f["name"] for f in embed3["fields"]]
    assert "Status" not in field_names3

    state = nap.load_state(state_path)
    assert state["cards"]["tv:95396"]["completed"] is True
    assert set(state["published_show_seasons"]) == {"777:1", "777:2", "777:3"}


def test_publish_tv_sonarr_tmdb_tvdb_mismatch_guard_and_404_resilience(tmp_path: Path):
    state_path = tmp_path / "state.json"
    client = FakeHttpClient(patch_status=404)

    # Pokémon: TMDB S25 requested, Sonarr has TVDB S1-S19 (zero overlap -> must NOT mark S25 ready)
    req_poke = {
        "id": 99,
        "type": "tv",
        "status": 2,
        "media": {"mediaType": "tv", "tmdbId": 60572, "tvdbId": 76703, "status": 3},
        "seasons": [{"seasonNumber": 25, "status": 3}],
    }
    detail_poke = {"id": 60572, "name": "Pokémon", "firstAirDate": "1997-04-01"}
    sonarr_poke = {
        "id": 5,
        "tvdbId": 76703,
        "seasons": [
            {"seasonNumber": 19, "statistics": {"episodeFileCount": 48, "episodeCount": 48}}
        ],
    }
    r_poke = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_poke,
        detail_poke,
        requested_seasons={25},
        sonarr_series=sonarr_poke,
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert r_poke["action"] == "noop"
    assert r_poke["reason"] == "no_seasons_ready"
    assert not client.post_calls

    # Existing card whose Discord message was deleted (404 on PATCH) fails soft without crashing
    nap.save_state(
        {
            "cards": {
                "tv:60572": {
                    "media_type": "tv",
                    "tmdb_id": 60572,
                    "message_id": "deleted-msg-1",
                    "ready_seasons": [24],
                    "requested_seasons": [24, 25],
                    "completed": False,
                }
            },
            "plex_recent_watermark_ts": None,
            "published_rating_keys": [],
            "published_show_seasons": [],
        },
        state_path,
    )
    req_poke_ready = {
        "id": 99,
        "type": "tv",
        "status": 2,
        "media": {"mediaType": "tv", "tmdbId": 60572, "status": 5},
        "seasons": [{"seasonNumber": 24, "status": 5}, {"seasonNumber": 25, "status": 5}],
    }
    r_404 = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_poke_ready,
        detail_poke,
        requested_seasons={24, 25},
        state_path=state_path,
        plex_config=None,
    )
    assert r_404["action"] == "error"
    assert r_404["reason"] == "webhook_message_404"
    # State was not falsely updated to completed=True
    assert nap.load_state(state_path)["cards"]["tv:60572"]["completed"] is False


def test_poll_plex_recently_added_bootstrap_debounce_grouping_and_dedup(tmp_path: Path):
    state_path = tmp_path / "state.json"

    # 1. Bootstrap missing watermark without posting history
    client = FakeHttpClient(
        recently_added=[
            {"ratingKey": "1", "type": "movie", "title": "Old Movie", "addedAt": 500}
        ]
    )
    boot = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        now_ts=1000.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert boot["action"] == "bootstrapped"
    assert boot["watermark_ts"] == 1000.0
    assert not client.post_calls
    assert nap.load_state(state_path)["plex_recent_watermark_ts"] == 1000.0

    # Pre-seed a Seerr-published show season (777:1) and movie ratingKey (101)
    state = nap.load_state(state_path)
    state["published_rating_keys"].append("101")
    state["published_show_seasons"].append("777:1")
    nap.save_state(state, state_path)

    # 2. Poll at t=1200 with:
    # - old/deduped movie 101 (addedAt=1050) -> skipped
    # - Seerr-covered episode in show 777 season 1 (addedAt=1060) -> skipped
    # - single weekly episode for show 888 season 2 ep 4 (addedAt=1070) -> posted
    # - multi-episode drop for show 999 season 1 ep 1 & 2 (addedAt=1075, 1080) -> grouped into 1 card
    # - undebounced episode for show 889 added at 1150 (only 50s old < 120s) -> NOT posted, watermark stays <= 1080
    client.recently_added = [
        {"ratingKey": "3001", "type": "episode", "grandparentRatingKey": "889", "grandparentTitle": "Silo", "parentIndex": 2, "index": 1, "title": "New Undebounced", "addedAt": 1150},
        {"ratingKey": "2002", "type": "episode", "grandparentRatingKey": "999", "grandparentTitle": "Fallout", "parentRatingKey": "990", "parentIndex": 1, "index": 2, "title": "The Target", "addedAt": 1080},
        {"ratingKey": "2001", "type": "episode", "grandparentRatingKey": "999", "grandparentTitle": "Fallout", "parentRatingKey": "990", "parentIndex": 1, "index": 1, "title": "The End", "addedAt": 1075},
        {"ratingKey": "1004", "type": "episode", "grandparentRatingKey": "888", "grandparentTitle": "Andor", "parentIndex": 2, "index": 4, "title": "Ever Been to Ghorman?", "summary": "Cassian goes undercover.", "addedAt": 1070},
        {"ratingKey": "7771", "type": "episode", "grandparentRatingKey": "777", "grandparentTitle": "Severance", "parentIndex": 1, "index": 9, "title": "The We We Are", "addedAt": 1060},
        {"ratingKey": "101", "type": "movie", "title": "Dune: Part Two", "year": 2024, "addedAt": 1050},
    ]

    res1 = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1200.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res1["action"] == "polled"
    assert res1["posted"] == 2
    assert res1["skipped"] == 2
    assert res1["has_undebounced"] is True
    assert res1["watermark_ts"] == 1080.0
    assert len(client.post_calls) == 2

    titles = [call[1]["embeds"][0]["title"] for call in client.post_calls]
    assert titles[0] == "Andor - Ever Been to Ghorman? (S2 · E4)"
    assert titles[1] == "Fallout - Season 1 (E1-E2)"
    assert client.post_calls[1][1]["embeds"][0]["description"] == "- E1: The End\n- E2: The Target"

    # 3. Next poll at t=1300: undebounced episode (addedAt=1150) is now 150s old >= 120s -> posted!
    client.post_calls.clear()
    res2 = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1300.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res2["posted"] == 1
    assert res2["watermark_ts"] == 1150.0
    assert client.post_calls[0][1]["embeds"][0]["title"] == "Silo - New Undebounced (S2 · E1)"

    # Verify /library/recentlyAdded sent Accept: application/json header and includeGuids=1
    recent_calls = [c for c in client.get_calls if c[0].endswith("/library/recentlyAdded")]
    assert recent_calls
    assert recent_calls[0][1] == {"Accept": "application/json", "X-Plex-Token": TEST_PLEX_TOKEN}
    assert recent_calls[0][2] == {"includeGuids": 1}


def test_poll_plex_recently_added_default_session_and_fail_soft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    state_path = tmp_path / "state.json"
    nap.save_state(
        {
            "cards": {},
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": [],
            "published_show_seasons": [],
        },
        state_path,
    )

    fake_session = FakeHttpClient(
        recently_added=[
            {
                "ratingKey": "4001",
                "type": "movie",
                "title": "Arrival",
                "year": 2016,
                "summary": "A linguist works with the military.",
                "addedAt": 1050,
            }
        ]
    )
    monkeypatch.setattr(nap.requests, "Session", lambda: fake_session)
    monkeypatch.setattr(nap, "get_discord_token", lambda: TEST_DISCORD_TOKEN)

    res = nap.poll_plex_recently_added(
        http_client=None,
        discord_token=None,
        state_path=state_path,
        now_ts=1300.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res["posted"] == 1
    assert fake_session.closed is True
    assert fake_session.post_calls[0][1]["embeds"][0]["title"] == "Arrival (2016)"

    # Unconfigured Plex fails soft without crashing
    for key in ("PLEX_URL", "PLEX_BASE_URL", "PLEX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(nap, "get_plex_config", lambda env_path="/secrets/env.json": None)
    noop_res = nap.poll_plex_recently_added(
        http_client=None,
        discord_token=None,
        state_path=state_path,
        now_ts=1400.0,
    )
    assert noop_res["action"] == "noop"
    assert noop_res["reason"] == "plex_unconfigured"


def test_poll_plex_recently_added_group_wide_debounce_trickle(tmp_path: Path):
    state_path = tmp_path / "state.json"
    nap.save_state(
        {
            "cards": {},
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": [],
            "published_show_seasons": [],
        },
        state_path,
    )

    # Poll 1 at T=1200: Ep 1 arrived 180s ago (1020, >120s), Ep 2 arrived 30s ago (1170, <120s)
    client = FakeHttpClient(
        recently_added=[
            {
                "ratingKey": "5002",
                "type": "episode",
                "grandparentRatingKey": "500",
                "grandparentTitle": "Slow Horses",
                "parentRatingKey": "501",
                "parentIndex": 4,
                "index": 2,
                "title": "A Stranger Comes to Town",
                "addedAt": 1170,
            },
            {
                "ratingKey": "5001",
                "type": "episode",
                "grandparentRatingKey": "500",
                "grandparentTitle": "Slow Horses",
                "parentRatingKey": "501",
                "parentIndex": 4,
                "index": 1,
                "title": "Identity Theft",
                "addedAt": 1020,
            },
        ]
    )

    res1 = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1200.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res1["action"] == "polled"
    assert res1["posted"] == 0
    assert res1["has_undebounced"] is True
    assert res1["watermark_ts"] <= 1020.0
    assert res1["watermark_ts"] == 1000.0
    assert not client.post_calls

    # Poll 2 at T+150s (1350): both Ep 1 (330s old) and Ep 2 (180s old) are >120s -> 1 combined card
    res2 = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1350.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res2["action"] == "polled"
    assert res2["posted"] == 1
    assert res2["has_undebounced"] is False
    assert res2["watermark_ts"] == 1170.0
    assert len(client.post_calls) == 1
    embed = client.post_calls[0][1]["embeds"][0]
    assert embed["title"] == "Slow Horses - Season 4 (E1-E2)"
    assert embed["description"] == "- E1: Identity Theft\n- E2: A Stranger Comes to Town"

    # Unrelated debounced movie added AFTER Ep 1 must not advance watermark past Ep 1 while Ep 2 is debouncing
    state_path2 = tmp_path / "state2.json"
    nap.save_state(
        {
            "cards": {},
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": [],
            "published_show_seasons": [],
        },
        state_path2,
    )
    client2 = FakeHttpClient(
        recently_added=[
            {
                "ratingKey": "6002",
                "type": "episode",
                "grandparentRatingKey": "600",
                "grandparentTitle": "The Pitt",
                "parentRatingKey": "601",
                "parentIndex": 1,
                "index": 2,
                "title": "8:00 A.M.",
                "addedAt": 1170,
            },
            {
                "ratingKey": "6999",
                "type": "movie",
                "title": "Anora",
                "year": 2024,
                "addedAt": 1050,
            },
            {
                "ratingKey": "6001",
                "type": "episode",
                "grandparentRatingKey": "600",
                "grandparentTitle": "The Pitt",
                "parentRatingKey": "601",
                "parentIndex": 1,
                "index": 1,
                "title": "7:00 A.M.",
                "addedAt": 1020,
            },
        ]
    )

    m_res1 = nap.poll_plex_recently_added(
        client2,
        TEST_DISCORD_TOKEN,
        state_path=state_path2,
        debounce_seconds=120.0,
        now_ts=1200.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert m_res1["posted"] == 1
    assert m_res1["watermark_ts"] == pytest.approx(1019.999)
    assert client2.post_calls[0][1]["embeds"][0]["title"] == "Anora (2024)"

    client2.post_calls.clear()
    m_res2 = nap.poll_plex_recently_added(
        client2,
        TEST_DISCORD_TOKEN,
        state_path=state_path2,
        debounce_seconds=120.0,
        now_ts=1350.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert m_res2["posted"] == 1
    assert m_res2["skipped"] == 1
    assert m_res2["watermark_ts"] == 1170.0
    assert client2.post_calls[0][1]["embeds"][0]["title"] == "The Pitt - Season 1 (E1-E2)"



def test_build_now_available_embed_richer_ui_and_episode_capping():
    plex_url = nap.build_plex_web_url(TEST_MACHINE_ID, "909")
    embed = nap.build_now_available_embed(
        title="Project Hail Mary",
        description="Ryland Grace wakes up alone.",
        plex_web_url=plex_url,
        requested_by="Ryan",
        media_meta="Andy Weir • 16h",
        action_label="Listen on Plex",
    )
    assert embed["fields"] == [
        {"name": "Details", "value": "Andy Weir • 16h", "inline": True},
        {"name": "Requested By", "value": "Ryan", "inline": True},
        {"name": "Plex", "value": f"[Listen on Plex]({plex_url})", "inline": True},
    ]

    six_eps = [
        {"ratingKey": str(i), "grandparentTitle": "The Bear", "parentIndex": 3, "index": i, "title": f"Ep {i}"}
        for i in range(1, 7)
    ]
    t6, d6, _ = nap._format_recent_episode_group(six_eps)
    assert t6 == "The Bear - Season 3 (E1-E6)"
    assert d6 == "\n".join(f"- E{i}: Ep {i}" for i in range(1, 7))

    eight_eps = [
        {"ratingKey": str(i), "grandparentTitle": "The Bear", "parentIndex": 3, "index": i, "title": f"Ep {i}"}
        for i in range(1, 9)
    ]
    t8, d8, _ = nap._format_recent_episode_group(eight_eps)
    assert t8 == "The Bear - Season 3 (E1-E8)"
    assert d8 == "\n".join([f"- E{i}: Ep {i}" for i in range(1, 6)] + ["...and 3 more episodes"])


def test_poll_plex_recently_added_collapsed_season_and_audiobook(tmp_path: Path):
    state_path = tmp_path / "state.json"
    nap.save_state(
        {
            "cards": {},
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": [],
            "published_show_seasons": ["777:1"],
        },
        state_path,
    )

    client = FakeHttpClient(
        recently_added=[
            {
                "ratingKey": "7771",
                "type": "season",
                "parentRatingKey": "777",
                "parentTitle": "Severance",
                "index": 1,
                "leafCount": 9,
                "addedAt": 1020,
            },
            {
                "ratingKey": "7772",
                "type": "season",
                "parentRatingKey": "777",
                "parentTitle": "Severance",
                "index": 2,
                "leafCount": 10,
                "summary": "Mark returns to Lumon.",
                "addedAt": 1030,
            },
            {
                "ratingKey": "401",
                "type": "album",
                "librarySectionID": "4",
                "title": "Project Hail Mary",
                "parentTitle": "Andy Weir",
                "duration": 57600000,
                "summary": "A lone astronaut must save Earth.",
                "addedAt": 1040,
            },
            {
                "ratingKey": "301",
                "type": "album",
                "librarySectionID": "2",
                "librarySectionTitle": "Music",
                "title": "Random Music Album",
                "parentTitle": "Some Band",
                "addedAt": 1050,
            },
        ]
    )

    res = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1300.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res["posted"] == 2
    assert res["skipped"] == 2  # season 777:1 (Seerr-covered) + music album 301
    assert len(client.post_calls) == 2

    season_embed = client.post_calls[0][1]["embeds"][0]
    assert season_embed["title"] == "Severance - Season 2"
    assert season_embed["description"] == "Mark returns to Lumon."
    assert {"name": "Details", "value": "10 episodes", "inline": True} in season_embed["fields"]
    assert {
        "name": "Plex",
        "value": f"[Watch on Plex]({nap.build_plex_web_url(TEST_MACHINE_ID, '7772')})",
        "inline": True,
    } in season_embed["fields"]

    book_embed = client.post_calls[1][1]["embeds"][0]
    assert book_embed["title"] == "Project Hail Mary"
    assert {"name": "Details", "value": "Andy Weir • 16h", "inline": True} in book_embed["fields"]
    assert {
        "name": "Plex",
        "value": f"[Listen on Plex]({nap.build_plex_web_url(TEST_MACHINE_ID, '401')})",
        "inline": True,
    } in book_embed["fields"]

    saved = nap.load_state(state_path)
    assert "7772" in saved["published_rating_keys"]
    assert "401" in saved["published_rating_keys"]
    assert "777:2" in saved["published_show_seasons"]

    # Second poll deduplicates both season and audiobook
    client.post_calls.clear()
    res2 = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1400.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res2["posted"] == 0
    assert not client.post_calls


def test_plex_thumb_fetch_and_multipart_webhook(tmp_path: Path):
    thumb_bytes = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
    oversized_bytes = b"x" * (nap.MAX_PLEX_THUMB_BYTES + 1)

    client = FakeHttpClient(
        thumbs={
            "/library/metadata/101/thumb/1": thumb_bytes,
            "/library/metadata/102/thumb/1": (oversized_bytes, 200, {"Content-Length": str(len(oversized_bytes))}),
            "/library/metadata/103/thumb/1": (b"err", 500, None),
        },
        recently_added=[
            {
                "ratingKey": "101",
                "type": "movie",
                "title": "Dune",
                "year": 2021,
                "duration": 9300000,
                "audienceRating": 8.4,
                "thumb": "/library/metadata/101/thumb/1",
                "addedAt": 1050,
            }
        ],
    )

    assert (
        nap._fetch_plex_thumb_bytes(
            client,
            TEST_PLEX_URL,
            TEST_PLEX_TOKEN,
            {"parentThumb": "/library/metadata/101/thumb/1"},
        )
        == thumb_bytes
    )
    assert (
        nap._fetch_plex_thumb_bytes(
            client,
            TEST_PLEX_URL,
            TEST_PLEX_TOKEN,
            {"grandparentThumb": "/library/metadata/101/thumb/1"},
        )
        == thumb_bytes
    )
    assert (
        nap._fetch_plex_thumb_bytes(
            client,
            TEST_PLEX_URL,
            TEST_PLEX_TOKEN,
            {"thumb": "/library/metadata/102/thumb/1"},
        )
        is None
    )
    assert (
        nap._fetch_plex_thumb_bytes(
            client,
            TEST_PLEX_URL,
            TEST_PLEX_TOKEN,
            {"thumb": "/library/metadata/103/thumb/1"},
        )
        is None
    )

    # Patch multipart verification
    ok, _ = nap._patch_webhook_message(
        client,
        nap.NOW_AVAILABLE_WEBHOOK_ID,
        TEST_WEBHOOK_TOKEN,
        "msg-55",
        {"title": "Patched"},
        attachment_bytes=thumb_bytes,
    )
    assert ok is True
    assert len(client.patch_multipart_calls) == 1
    patch_url, patch_data, patch_files, patch_headers = client.patch_multipart_calls[0]
    assert patch_url.endswith("/messages/msg-55")
    assert patch_headers is None
    assert json.loads(patch_data["payload_json"])["embeds"][0]["thumbnail"] == {
        "url": "attachment://poster.jpg"
    }
    assert patch_files["files[0]"] == ("poster.jpg", thumb_bytes, "image/jpeg")

    # End-to-end poll_plex_recently_added uploads poster.jpg as multipart attachment
    state_path = tmp_path / "state.json"
    nap.save_state(
        {
            "cards": {},
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": [],
            "published_show_seasons": [],
        },
        state_path,
    )
    res = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1300.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res["posted"] == 1
    assert len(client.post_multipart_calls) == 1
    _, post_data, post_files, post_headers = client.post_multipart_calls[0]
    assert post_headers is None
    post_embed = json.loads(post_data["payload_json"])["embeds"][0]
    assert post_embed["thumbnail"] == {"url": "attachment://poster.jpg"}
    assert {"name": "Details", "value": "2h 35m • ⭐ 8.4", "inline": True} in post_embed["fields"]
    assert post_files["files[0]"] == ("poster.jpg", thumb_bytes, "image/jpeg")


def test_plex_thumb_transcode_params_and_direct_fallback():
    transcoded_bytes = b"\xff\xd8\xff\xe0transcoded-50kb-jpeg"
    direct_bytes = b"\xff\xd8\xff\xe0direct-fallback-jpeg"
    oversized_bytes = b"x" * (nap.MAX_PLEX_THUMB_BYTES + 1)

    # 1. Primary path uses /photo/:/transcode even when raw poster exceeds 2 MB
    client = FakeHttpClient(
        transcode_thumbs={
            "/library/metadata/101/thumb/1": transcoded_bytes,
            "/library/metadata/201/thumb/1": (b"err", 500, None),
            "/library/metadata/202/thumb/1": b"",
            "/library/metadata/203/thumb/1": (oversized_bytes, 200, {"Content-Length": str(len(oversized_bytes))}),
        },
        thumbs={
            "/library/metadata/101/thumb/1": (oversized_bytes, 200, {"Content-Length": str(len(oversized_bytes))}),
            "/library/metadata/201/thumb/1": direct_bytes,
            "/library/metadata/202/thumb/1": direct_bytes,
            "/library/metadata/203/thumb/1": direct_bytes,
        },
    )

    assert (
        nap._fetch_plex_thumb_bytes(
            client,
            TEST_PLEX_URL,
            TEST_PLEX_TOKEN,
            {"thumb": "library/metadata/101/thumb/1"},
        )
        == transcoded_bytes
    )
    assert len(client.get_calls) == 1
    req_url, req_headers, _ = client.get_calls[0]
    parsed = urllib.parse.urlparse(req_url)
    assert parsed.path == "/photo/:/transcode"
    assert urllib.parse.parse_qs(parsed.query) == {
        "width": ["400"],
        "height": ["600"],
        "minSize": ["1"],
        "upscale": ["1"],
        "url": ["/library/metadata/101/thumb/1"],
    }
    assert req_headers == {"X-Plex-Token": TEST_PLEX_TOKEN}

    # 2. Fallback to direct URL on transcoder HTTP error, empty response, or >2MB response
    for rating_key in ("201", "202", "203"):
        client.get_calls.clear()
        thumb_path = f"/library/metadata/{rating_key}/thumb/1"
        assert (
            nap._fetch_plex_thumb_bytes(
                client,
                TEST_PLEX_URL,
                TEST_PLEX_TOKEN,
                {"thumb": thumb_path},
            )
            == direct_bytes
        )
        assert len(client.get_calls) == 2
        assert urllib.parse.urlparse(client.get_calls[0][0]).path == "/photo/:/transcode"
        assert client.get_calls[1][0] == f"{TEST_PLEX_URL}{thumb_path}"
        assert client.get_calls[1][1] == {"X-Plex-Token": TEST_PLEX_TOKEN}

    # 3. Slash-only thumb path fails soft without making HTTP calls
    client.get_calls.clear()
    assert nap._fetch_plex_thumb_bytes(client, TEST_PLEX_URL, TEST_PLEX_TOKEN, {"thumb": "/"}) is None
    assert not client.get_calls


def test_double_post_race_guard_both_directions(tmp_path: Path):
    # Direction 1: Plex poller already posted movie ratingKey="501" -> Seerr must noop
    state_path = tmp_path / "state1.json"
    nap.save_state(
        {
            "cards": {},
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": ["501"],
            "published_show_seasons": ["777:1"],
        },
        state_path,
    )
    client = FakeHttpClient(
        sections={
            "1": [
                {
                    "ratingKey": "501",
                    "title": "Dune: Part Two",
                    "year": 2024,
                    "Guid": [{"id": "tmdb://693134"}],
                }
            ],
            "3": [
                {
                    "ratingKey": "777",
                    "title": "Severance",
                    "year": 2022,
                    "Guid": [{"id": "tmdb://95396"}],
                }
            ],
        }
    )

    m_res = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req={"id": 1, "type": "movie", "status": 5, "media": {"mediaType": "movie", "tmdbId": 693134, "status": 5}},
        detail={"id": 693134, "title": "Dune: Part Two", "releaseDate": "2024-03-01"},
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert m_res["action"] == "noop"
    assert m_res["reason"] == "already_published"
    assert not client.post_calls

    # Direction 1b: Plex collapsed-season already recorded 777:1 -> Seerr TV with no card must noop
    tv_res = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req={
            "id": 2,
            "type": "tv",
            "status": 5,
            "media": {"mediaType": "tv", "tmdbId": 95396, "status": 5},
            "seasons": [{"seasonNumber": 1, "status": 5}],
        },
        detail={"id": 95396, "name": "Severance", "firstAirDate": "2022-02-18"},
        requested_seasons={1},
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert tv_res["action"] == "noop"
    assert tv_res["reason"] == "already_published"
    assert not client.post_calls

    # Direction 2: Seerr posted card keyed by movie:tvdb:88888 (or with rating_key="502") -> Plex poller skips
    state_path2 = tmp_path / "state2.json"
    nap.save_state(
        {
            "cards": {
                "movie:tvdb:88888": {
                    "media_type": "movie",
                    "tmdb_id": None,
                    "tvdb_id": 88888,
                    "rating_key": "502",
                    "message_id": "9100",
                    "completed": True,
                }
            },
            "plex_recent_watermark_ts": 1000.0,
            "published_rating_keys": [],
            "published_show_seasons": [],
        },
        state_path2,
    )
    client2 = FakeHttpClient(
        recently_added=[
            {
                "ratingKey": "502",
                "type": "movie",
                "title": "Some TVDB Movie",
                "year": 2025,
                "addedAt": 1050,
            },
            {
                "ratingKey": "503",
                "type": "movie",
                "title": "Same TVDB Guid Movie",
                "year": 2025,
                "Guid": [{"id": "tvdb://88888"}],
                "addedAt": 1060,
            },
        ]
    )
    p_res = nap.poll_plex_recently_added(
        client2,
        TEST_DISCORD_TOKEN,
        state_path=state_path2,
        debounce_seconds=120.0,
        now_ts=1300.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert p_res["posted"] == 0
    assert p_res["skipped"] == 2
    assert not client2.post_calls


def test_publish_tv_future_season_request_posts_fresh_card_and_metadata(tmp_path: Path):
    state_path = tmp_path / "state.json"
    nap.save_state(
        {
            "cards": {
                "tv:95396": {
                    "media_type": "tv",
                    "tmdb_id": 95396,
                    "tvdb_id": 371980,
                    "title": "Severance",
                    "year": 2022,
                    "message_id": "8901",
                    "rating_key": "777",
                    "requested_seasons": [1],
                    "ready_seasons": [1],
                    "completed": True,
                }
            },
            "plex_recent_watermark_ts": None,
            "published_rating_keys": [],
            "published_show_seasons": ["777:1"],
        },
        state_path,
    )

    client = FakeHttpClient(
        sections={
            "3": [
                {
                    "ratingKey": "777",
                    "title": "Severance",
                    "year": 2022,
                    "Guid": [{"id": "tmdb://95396"}, {"id": "tvdb://371980"}],
                }
            ]
        }
    )

    req_s2 = {
        "id": 22,
        "type": "tv",
        "status": 2,
        "requestedBy": {"displayName": "Ryan"},
        "media": {"mediaType": "tv", "tmdbId": 95396, "tvdbId": 371980, "status": 4},
        "seasons": [{"seasonNumber": 2, "status": 5}],
    }
    detail_s2 = {
        "id": 95396,
        "name": "Severance",
        "firstAirDate": "2022-02-18",
        "overview": "Mark returns for season 2.",
        "posterPath": "/sev.jpg",
        "voteAverage": 8.7,
        "seasons": [{"seasonNumber": 2, "episodeCount": 10}],
        "mediaInfo": {
            "tvdbId": 371980,
            "seasons": [{"seasonNumber": 1, "status": 5}, {"seasonNumber": 2, "status": 5}],
        },
    }

    res = nap.publish_seerr_availability(
        client,
        TEST_DISCORD_TOKEN,
        req_s2,
        detail_s2,
        requested_seasons={2},
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert res["action"] == "posted"
    assert res["message_id"] != "8901"
    assert not client.patch_calls
    assert len(client.post_calls) == 1

    embed = client.post_calls[0][1]["embeds"][0]
    assert embed["title"] == "Severance (2022) - Season 2"
    assert {"name": "Details", "value": "10 episodes • ⭐ 8.7", "inline": True} in embed["fields"]
    assert {"name": "Requested By", "value": "Ryan", "inline": True} in embed["fields"]
    assert {
        "name": "Plex",
        "value": f"[Watch on Plex]({nap.build_plex_web_url(TEST_MACHINE_ID, '777')})",
        "inline": True,
    } in embed["fields"]

    saved = nap.load_state(state_path)
    assert saved["cards"]["tv:95396"]["message_id"] == res["message_id"]
    assert saved["cards"]["tv:95396"]["requested_seasons"] == [2]
    assert saved["cards"]["tv:95396"]["completed"] is True
    assert {"777:1", "777:2"}.issubset(set(saved["published_show_seasons"]))


def test_publish_book_availability_plex_and_calibre(tmp_path: Path):
    state_path = tmp_path / "state.json"
    thumb_bytes = b"\xff\xd8\xff\xe0audiobook-cover"
    client = FakeHttpClient(
        sections={
            "4": [
                {
                    "ratingKey": "450",
                    "title": "Dune Messiah",
                    "parentTitle": "Frank Herbert",
                    "duration": 32400000,
                    "thumb": "/library/metadata/450/thumb/1",
                    "summary": "Twelve years after Dune.",
                }
            ]
        },
        thumbs={"/library/metadata/450/thumb/1": thumb_bytes},
        recently_added=[
            {
                "ratingKey": "450",
                "type": "album",
                "librarySectionID": "4",
                "title": "Dune Messiah",
                "parentTitle": "Frank Herbert",
                "addedAt": 1050,
            }
        ],
    )

    # 1. Calibre ebook with cover_url and Calibre action label
    cal_res = nap.publish_book_availability(
        client,
        TEST_DISCORD_TOKEN,
        title="The Creative Act",
        author="Rick Rubin",
        requested_by="Laura",
        cover_url="https://covers.example.com/creative.jpg",
        action_url="https://calibre.example.com/book/42",
        action_label="Calibre",
        source="calibre",
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert cal_res["action"] == "posted"
    assert cal_res["media_key"] == "book:the creative act"
    cal_embed = client.post_calls[0][1]["embeds"][0]
    assert cal_embed["thumbnail"] == {"url": "https://covers.example.com/creative.jpg"}
    assert {"name": "Details", "value": "Rick Rubin", "inline": True} in cal_embed["fields"]
    assert {"name": "Requested By", "value": "Laura", "inline": True} in cal_embed["fields"]
    assert {
        "name": "Calibre",
        "value": "[Calibre](https://calibre.example.com/book/42)",
        "inline": True,
    } in cal_embed["fields"]

    # Dedup same Calibre book
    cal_dup = nap.publish_book_availability(
        client,
        TEST_DISCORD_TOKEN,
        title="The Creative Act!",
        source="calibre",
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert cal_dup["action"] == "noop"
    assert cal_dup["reason"] == "already_published"

    # 2. Plex audiobook resolves section 4 item + uploads thumb attachment
    plex_res = nap.publish_book_availability(
        client,
        TEST_DISCORD_TOKEN,
        title="Dune Messiah",
        requested_by="Ryan",
        source="plex",
        state_path=state_path,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert plex_res["action"] == "posted"
    assert plex_res["rating_key"] == "450"
    assert len(client.post_multipart_calls) == 1
    book_payload = json.loads(client.post_multipart_calls[0][1]["payload_json"])
    book_embed = book_payload["embeds"][0]
    assert book_embed["thumbnail"] == {"url": "attachment://poster.jpg"}
    assert {"name": "Details", "value": "Frank Herbert • 9h", "inline": True} in book_embed["fields"]
    assert {
        "name": "Plex",
        "value": f"[Listen on Plex]({nap.build_plex_web_url(TEST_MACHINE_ID, '450')})",
        "inline": True,
    } in book_embed["fields"]

    # 3. Plex recentlyAdded poller skips already-published book
    state = nap.load_state(state_path)
    state["plex_recent_watermark_ts"] = 1000.0
    nap.save_state(state, state_path)
    client.post_calls.clear()
    poll_res = nap.poll_plex_recently_added(
        client,
        TEST_DISCORD_TOKEN,
        state_path=state_path,
        debounce_seconds=120.0,
        now_ts=1300.0,
        plex_config=(TEST_PLEX_URL, TEST_PLEX_TOKEN),
    )
    assert poll_res["posted"] == 0
    assert poll_res["skipped"] == 1
    assert not client.post_calls
