#!/usr/bin/env python3
"""Unit tests for tools/ble_motion_detector.py (synthetic MACs & RFC 5737 IPs only)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Self

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.ble_motion_detector import (
    BleMotionTracker,
    HaBleStreamClient,
    build_scanner_area_map,
    build_ws_url,
    extract_known_ibeacons_from_states,
    format_human_summary,
    identify_manufacturer,
    load_ha_config,
    parse_ibeacon_uuid,
    redact_mac,
)

PROXY_LIVING = "AA:BB:CC:00:01:01"
PROXY_KITCHEN = "AA:BB:CC:00:01:02"
PROXY_HALLWAY = "AA:BB:CC:00:01:03"
SCANNER_AREAS = {
    PROXY_LIVING: "Living Room",
    PROXY_KITCHEN: "Kitchen",
    PROXY_HALLWAY: "Hallway",
}

DEV_UNKNOWN_1 = "AA:BB:CC:00:00:01"
DEV_UNKNOWN_2 = "AA:BB:CC:00:00:02"
DEV_STATIC_1 = "AA:BB:CC:00:00:10"
DEV_OUTDOOR_1 = "AA:BB:CC:00:00:20"
DEV_SINGLE_PROXY = "AA:BB:CC:00:00:30"
DEV_HOUSEHOLD_1 = "AA:BB:CC:00:00:40"

TEST_IBEACON_UUID = "e2c56db5-dffb-48d2-b060-d0f5a71096e0"
TEST_IBEACON_HEX = "0215" + TEST_IBEACON_UUID.replace("-", "") + "00640001c5"


def test_load_ha_config_env_and_file_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HA_BASE_URL", "http://198.51.100.10:8123/")
    monkeypatch.setenv("HA_ACCESS_TOKEN", "synthetic-test-token-1")
    url, token = load_ha_config(tmp_path / "missing.json")
    assert url == "http://198.51.100.10:8123"
    assert token == "synthetic-test-token-1"
    assert build_ws_url(url) == "ws://198.51.100.10:8123/api/websocket"
    assert build_ws_url("https://203.0.113.20:8123") == "wss://203.0.113.20:8123/api/websocket"

    monkeypatch.delenv("HA_BASE_URL", raising=False)
    monkeypatch.delenv("HA_ACCESS_TOKEN", raising=False)
    cfg_file = tmp_path / "env.json"
    cfg_file.write_text(
        json.dumps({"HA_BASE_URL": "http://203.0.113.50:8123", "HA_ACCESS_TOKEN": "file-token"}),
        encoding="utf-8",
    )
    url2, token2 = load_ha_config(cfg_file)
    assert url2 == "http://203.0.113.50:8123"
    assert token2 == "file-token"

    with pytest.raises(ValueError, match="HA_BASE_URL"):
        load_ha_config(tmp_path / "nonexistent.json")

    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="Failed to read"):
        load_ha_config(bad_file)


def test_parse_ibeacon_uuid_and_manufacturer() -> None:
    assert parse_ibeacon_uuid({"76": TEST_IBEACON_HEX.upper()}) == TEST_IBEACON_UUID
    assert parse_ibeacon_uuid({76: bytes.fromhex(TEST_IBEACON_HEX)}) == TEST_IBEACON_UUID
    assert parse_ibeacon_uuid({76: "0215deadbeef"}) is None
    assert parse_ibeacon_uuid({"224": "0215" + "ab" * 16}) is None
    assert parse_ibeacon_uuid(None) is None

    assert identify_manufacturer({"76": TEST_IBEACON_HEX}) == "Apple"
    assert identify_manufacturer({224: "010203"}) == "Google"
    assert redact_mac(DEV_UNKNOWN_1) == "**:**:**:00:00:01"


def test_extract_known_ibeacons_and_scanner_area_map() -> None:
    states = [
        {
            "entity_id": "sensor.phone_alpha_ble_transmitter",
            "state": "Transmitting",
            "attributes": {"id": f"{TEST_IBEACON_UUID.upper()}_100_1"},
        },
        {
            "entity_id": "sensor.phone_beta_ble_transmitter",
            "state": "Stopped",
            "attributes": {"id": "11111111-2222-3333-4444-555555555555_1_2"},
        },
        {
            "entity_id": "sensor.unrelated_sensor",
            "state": "Transmitting",
            "attributes": {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee_1_1"},
        },
    ]
    assert extract_known_ibeacons_from_states(states) == {TEST_IBEACON_UUID}

    areas = [
        {"area_id": "living_room", "name": "Living Room"},
        {"area_id": "kitchen", "name": "Kitchen"},
    ]
    devices = [
        {
            "id": "dev1",
            "area_id": "living_room",
            "connections": [["mac", PROXY_LIVING.lower()]],
            "name": "ESPProxy 1",
        },
        {
            "id": "dev2",
            "area_id": "kitchen",
            "identifiers": [["bluetooth", PROXY_KITCHEN.lower()]],
            "name": "ESPProxy 2",
        },
    ]
    scanners = [
        {"source": PROXY_HALLWAY.lower(), "name": "Hallway Proxy", "area": "Hallway"},
    ]
    area_map = build_scanner_area_map(areas, devices, scanners)
    assert area_map == {
        PROXY_LIVING: "Living Room",
        PROXY_KITCHEN: "Kitchen",
        PROXY_HALLWAY: "Hallway",
    }


def test_indoor_rssi_and_multi_proxy_gating() -> None:
    tracker = BleMotionTracker(
        baseline_seconds=0.0,
        start_time=0.0,
        scanner_areas=SCANNER_AREAS,
    )

    # Weak outdoor device heard by 2 proxies: filtered out (< -75 dBm)
    tracker.ingest_advertisement(DEV_OUTDOOR_1, PROXY_LIVING, -82, 10.0)
    tracker.ingest_advertisement(DEV_OUTDOOR_1, PROXY_KITCHEN, -86, 10.0)
    tracker.ingest_advertisement(DEV_OUTDOOR_1, PROXY_LIVING, -88, 12.0)
    tracker.ingest_advertisement(DEV_OUTDOOR_1, PROXY_KITCHEN, -79, 12.0)

    # Single-proxy strong device: filtered out (< 2 proxies)
    tracker.ingest_advertisement(DEV_SINGLE_PROXY, PROXY_LIVING, -58, 10.0)
    tracker.ingest_advertisement(DEV_SINGLE_PROXY, PROXY_LIVING, -72, 12.0)

    snap = tracker.snapshot(12.0)
    assert snap["moving_unknown_detected"] is False
    assert snap["moving_unknown_count"] == 0
    assert snap["total_active_count"] == 2
    assert snap["rooms_occupied"] == {}


def test_auto_baselining_and_persistence(tmp_path: Path) -> None:
    tracker = BleMotionTracker(
        baseline_seconds=120.0,
        static_variance_db=8.0,
        start_time=0.0,
        scanner_areas=SCANNER_AREAS,
    )

    # Static indoor device across baseline with low RSSI spread (<= 8 dB)
    for t, r_liv, r_kit in [(10.0, -61, -72), (50.0, -60, -73), (90.0, -62, -71), (110.0, -61, -72)]:
        tracker.ingest_advertisement(DEV_STATIC_1, PROXY_LIVING, r_liv, t)
        tracker.ingest_advertisement(DEV_STATIC_1, PROXY_KITCHEN, r_kit, t)

    # Weak outdoor static device shouldn't count as indoor static
    tracker.ingest_advertisement(DEV_OUTDOOR_1, PROXY_LIVING, -84, 15.0)
    tracker.ingest_advertisement(DEV_OUTDOOR_1, PROXY_KITCHEN, -85, 15.0)

    pre = tracker.snapshot(115.0)
    assert pre["baseline_complete"] is False
    assert pre["static_count"] == 0

    post = tracker.snapshot(125.0)
    assert post["baseline_complete"] is True
    assert post["static_count"] == 1
    assert post["moving_unknown_detected"] is False

    # Even if static device later gets bumped slightly, it stays suppressed
    tracker.ingest_advertisement(DEV_STATIC_1, PROXY_KITCHEN, -55, 130.0)
    assert tracker.snapshot(130.0)["moving_unknown_detected"] is False

    state_file = tmp_path / "baseline.json"
    tracker.save_baseline(state_file)

    tracker2 = BleMotionTracker(
        baseline_seconds=120.0,
        start_time=200.0,
        scanner_areas=SCANNER_AREAS,
    )
    loaded = tracker2.load_baseline(state_file)
    assert loaded == 1
    tracker2.ingest_advertisement(DEV_STATIC_1, PROXY_LIVING, -60, 205.0)
    tracker2.ingest_advertisement(DEV_STATIC_1, PROXY_KITCHEN, -55, 205.0)
    assert tracker2.snapshot(205.0)["static_count"] == 1
    assert tracker2.snapshot(205.0)["moving_unknown_detected"] is False


def test_proxy_handoff_detection() -> None:
    tracker = BleMotionTracker(
        baseline_seconds=60.0,
        start_time=0.0,
        scanner_areas=SCANNER_AREAS,
    )

    # Initially strongest in Living Room
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_LIVING, -60, 70.0, manufacturer_data={"76": "0102"})
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_KITCHEN, -74, 70.0)

    # Handoff to Kitchen
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_LIVING, -75, 76.0)
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_KITCHEN, -59, 76.0)

    snap = tracker.snapshot(76.0)
    assert snap["moving_unknown_detected"] is True
    assert snap["moving_unknown_count"] == 1
    assert snap["rooms_occupied"] == {"Kitchen": 1}
    dev = snap["devices"][0]
    assert dev["id"] == "**:**:**:00:00:01"
    assert dev["room"] == "Kitchen"
    assert dev["best_rssi"] == -59
    assert dev["proxy_count"] == 2
    assert dev["reason"] == "proxy_handoff"
    assert dev["manufacturer"] == "Apple"


def test_rssi_delta_movement_detection() -> None:
    tracker = BleMotionTracker(
        baseline_seconds=120.0,
        rssi_delta_db=10.0,
        start_time=0.0,
        scanner_areas=SCANNER_AREAS,
    )

    # Device seen during baseline with >= 10 dB swing in same room -> detected & never promoted static
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_LIVING, -73, 10.0)
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_KITCHEN, -75, 10.0)
    assert tracker.snapshot(10.0)["moving_unknown_detected"] is False

    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_LIVING, -61, 18.0)
    snap = tracker.snapshot(18.0)
    assert snap["moving_unknown_detected"] is True
    assert snap["devices"][0]["reason"] == "rssi_delta"
    assert snap["rooms_occupied"] == {"Living Room": 1}

    # Ensure it was NOT promoted to static_macs after baseline completes
    after_baseline = tracker.snapshot(130.0)
    assert after_baseline["baseline_complete"] is True
    assert after_baseline["static_count"] == 0


def test_post_baseline_fresh_strong_arrival_detection() -> None:
    tracker = BleMotionTracker(
        baseline_seconds=120.0,
        arrival_rssi_threshold=-72,
        start_time=0.0,
        scanner_areas=SCANNER_AREAS,
    )

    # Weak post-baseline arrival (-74 < -72) should NOT immediately trigger fresh_arrival
    tracker.ingest_advertisement(DEV_UNKNOWN_2, PROXY_LIVING, -74, 130.0)
    tracker.ingest_advertisement(DEV_UNKNOWN_2, PROXY_KITCHEN, -75, 130.0)
    assert tracker.snapshot(130.0)["moving_unknown_detected"] is False

    # Strong post-baseline arrival (>= -72 on >= 2 proxies) triggers fresh_arrival
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_HALLWAY, -64, 135.0, manufacturer_data={224: "abcd"})
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_LIVING, -70, 135.0)
    snap = tracker.snapshot(135.0)
    assert snap["moving_unknown_detected"] is True
    assert snap["moving_unknown_count"] == 1
    assert snap["rooms_occupied"] == {"Hallway": 1}
    assert snap["devices"][0]["reason"] == "fresh_arrival"
    assert snap["devices"][0]["manufacturer"] == "Google"


def test_ibeacon_household_exclusion() -> None:
    tracker = BleMotionTracker(
        baseline_seconds=60.0,
        start_time=0.0,
        known_ibeacon_uuids=[TEST_IBEACON_UUID],
        known_macs=["AA:BB:CC:00:00:55"],
        scanner_areas=SCANNER_AREAS,
    )

    # Rotating MAC carrying household HA Companion iBeacon UUID
    tracker.ingest_advertisement(
        DEV_HOUSEHOLD_1,
        PROXY_LIVING,
        -55,
        70.0,
        manufacturer_data={"76": TEST_IBEACON_HEX},
    )
    tracker.ingest_advertisement(
        DEV_HOUSEHOLD_1,
        PROXY_KITCHEN,
        -60,
        70.0,
        manufacturer_data={"76": TEST_IBEACON_HEX},
    )
    # Explicitly allowlisted MAC
    tracker.ingest_advertisement("AA:BB:CC:00:00:55", PROXY_LIVING, -55, 70.0)
    tracker.ingest_advertisement("AA:BB:CC:00:00:55", PROXY_KITCHEN, -60, 70.0)

    snap = tracker.snapshot(70.0)
    assert snap["moving_unknown_detected"] is False
    assert snap["moving_unknown_count"] == 0
    assert snap["total_active_count"] == 0


def test_ttl_expiration_clears_detection() -> None:
    tracker = BleMotionTracker(
        baseline_seconds=60.0,
        ttl_seconds=90.0,
        start_time=0.0,
        scanner_areas=SCANNER_AREAS,
    )

    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_LIVING, -62, 70.0)
    tracker.ingest_advertisement(DEV_UNKNOWN_1, PROXY_KITCHEN, -68, 70.0)
    assert tracker.snapshot(70.0)["moving_unknown_detected"] is True

    # Still within 90s TTL at t=159
    assert tracker.snapshot(159.0)["moving_unknown_detected"] is True

    # Expired after > 90s TTL at t=161
    expired = tracker.snapshot(161.0)
    assert expired["moving_unknown_detected"] is False
    assert expired["moving_unknown_count"] == 0
    assert expired["rooms_occupied"] == {}
    assert expired["total_active_count"] == 0
    assert "CLEAR" in format_human_summary(expired)
    json.dumps(expired)


class _FakeResponse:
    def __init__(self, payload: Any = None) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> Any:
        return self._payload

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _FakeWsMsg:
    def __init__(self, msg_type: Any, data: str) -> None:
        self.type = msg_type
        self.data = data


class _FakeWebSocket:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._handshake_queue: list[dict[str, Any]] = [{"type": "auth_required"}]
        self._events = list(events)

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent.append(payload)
        msg_type = payload.get("type")
        msg_id = payload.get("id")
        if msg_type == "auth":
            self._handshake_queue.append({"type": "auth_ok"})
        elif msg_type == "config/area_registry/list":
            self._handshake_queue.append(
                {
                    "id": msg_id,
                    "type": "result",
                    "success": True,
                    "result": [{"area_id": "living", "name": "Living Room"}, {"area_id": "kitchen", "name": "Kitchen"}],
                }
            )
        elif msg_type == "config/device_registry/list":
            self._handshake_queue.append(
                {
                    "id": msg_id,
                    "type": "result",
                    "success": True,
                    "result": [
                        {"area_id": "living", "connections": [["mac", PROXY_LIVING]]},
                        {"area_id": "kitchen", "connections": [["mac", PROXY_KITCHEN]]},
                    ],
                }
            )
        elif msg_type in ("bluetooth/subscribe_scanner_details", "bluetooth/subscribe_advertisements"):
            self._handshake_queue.append({"id": msg_id, "type": "result", "success": True, "result": None})

    async def receive_json(self) -> dict[str, Any]:
        return self._handshake_queue.pop(0)

    async def receive(self) -> _FakeWsMsg:
        import aiohttp

        if self._events:
            return _FakeWsMsg(aiohttp.WSMsgType.TEXT, json.dumps(self._events.pop(0)))
        await asyncio.sleep(0.05)
        raise TimeoutError

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _FakeSession:
    def __init__(self, states: list[dict[str, Any]], ws: _FakeWebSocket) -> None:
        self._states = states
        self._ws = ws
        self.posted: list[tuple[str, dict[str, Any]]] = []

    def get(self, _url: str, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(self._states)

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.posted.append((url, kwargs["json"]))
        return _FakeResponse({})

    def ws_connect(self, _url: str, **_kwargs: Any) -> _FakeWebSocket:
        return self._ws

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


def test_ha_ble_stream_client_run_once_mocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import aiohttp

    states = [
        {
            "entity_id": "sensor.household_phone_ble_transmitter",
            "state": "Transmitting",
            "attributes": {"id": f"{TEST_IBEACON_UUID}_1_1"},
        }
    ]
    ws_events = [
        {
            "id": 4,
            "type": "event",
            "event": {
                "add": [
                    {
                        "address": DEV_HOUSEHOLD_1,
                        "source": PROXY_LIVING,
                        "rssi": -55,
                        "manufacturer_data": {"76": TEST_IBEACON_HEX},
                    },
                    {
                        "address": DEV_HOUSEHOLD_1,
                        "source": PROXY_KITCHEN,
                        "rssi": -62,
                        "manufacturer_data": {"76": TEST_IBEACON_HEX},
                    },
                    {
                        "address": DEV_UNKNOWN_1,
                        "source": PROXY_LIVING,
                        "rssi": -63,
                        "manufacturer_data": {"76": "010203"},
                    },
                    {
                        "address": DEV_UNKNOWN_1,
                        "source": PROXY_KITCHEN,
                        "rssi": -70,
                    },
                ]
            },
        }
    ]
    fake_ws = _FakeWebSocket(ws_events)
    fake_session = _FakeSession(states, fake_ws)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda: fake_session)

    now = [100.0]

    def fake_clock() -> float:
        now[0] += 0.1
        return now[0]

    tracker = BleMotionTracker(baseline_seconds=0.0, start_time=100.0)
    state_file = tmp_path / "state.json"
    client = HaBleStreamClient(
        base_url="http://198.51.100.10:8123",
        token="synthetic-token",
        tracker=tracker,
        publish_ha=True,
        state_file=state_file,
        clock=fake_clock,
    )

    snap = asyncio.run(client.run_once(duration=0.25))
    assert snap["moving_unknown_detected"] is True
    assert snap["moving_unknown_count"] == 1
    assert snap["rooms_occupied"] == {"Living Room": 1}
    assert snap["devices"][0]["reason"] == "fresh_arrival"

    posted_entities = {url.rsplit("/", 1)[-1]: body for url, body in fake_session.posted}
    assert posted_entities["binary_sensor.ble_unknown_moving_device"]["state"] == "on"
    assert posted_entities["sensor.ble_unknown_moving_count"]["state"] == "1"
