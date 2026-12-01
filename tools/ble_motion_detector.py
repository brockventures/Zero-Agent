#!/usr/bin/env python3
"""Anonymous Unknown-BLE Moving Device Detector via Home Assistant WebSocket API.

Subscribes to Home Assistant's live ``bluetooth/subscribe_advertisements`` stream
across ESPHome Bluetooth proxies, auto-baselines stationary indoor electronics,
excludes known household HA Companion ``*_ble_transmitter`` iBeacons, and
detects moving unknown indoor BLE devices by room.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import aiohttp
except ImportError:  # pragma: no cover - optional when running tracker-only unit tests
    aiohttp = None  # type: ignore[assignment]

LOGGER = logging.getLogger("ble_motion_detector")

DEFAULT_ENV_PATH = "/secrets/env.json"

MANUFACTURER_NAMES: dict[int, str] = {
    6: "Microsoft",
    13: "Texas Instruments",
    76: "Apple",
    89: "Nordic Semiconductor",
    107: "Bose",
    117: "Samsung",
    224: "Google",
    265: "Sonos",
    343: "Amazon",
    757: "Tile",
    1221: "Roku",
}


def normalize_mac(value: str) -> str:
    """Normalize a MAC or scanner address to stripped uppercase."""
    return value.strip().upper()


def redact_mac(mac: str) -> str:
    """Redact the OUI prefix of a MAC address for safe summary output."""
    norm = normalize_mac(mac)
    if len(norm) == 17 and norm.count(":") == 5:
        return f"**:**:**:{norm[-8:]}"
    if len(norm) > 6:
        return f"...{norm[-6:]}"
    return norm


def normalize_uuid(raw: str) -> str | None:
    """Normalize a 128-bit UUID string to lowercase 8-4-4-4-12 format."""
    cleaned = raw.strip().strip("{}").replace("-", "").lower()
    if len(cleaned) != 32:
        return None
    try:
        int(cleaned, 16)
    except ValueError:
        return None
    return (
        f"{cleaned[0:8]}-{cleaned[8:12]}-{cleaned[12:16]}-"
        f"{cleaned[16:20]}-{cleaned[20:32]}"
    )


def _coerce_manufacturer_hex(payload: Any) -> str | None:
    """Convert raw manufacturer payload (hex string, bytes, or byte list) to lowercase hex."""
    if isinstance(payload, str):
        cleaned = payload.replace(" ", "").replace(":", "").replace("-", "").lower()
        return cleaned if cleaned else None
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).hex()
    if isinstance(payload, (list, tuple)):
        try:
            return bytes(int(b) for b in payload).hex()
        except (ValueError, TypeError):
            return None
    return None


def parse_ibeacon_uuid(manufacturer_data: dict[Any, Any] | None) -> str | None:
    """Extract normalized lowercase iBeacon UUID from Apple manufacturer data (key 76 / '76')."""
    if not isinstance(manufacturer_data, dict):
        return None
    payload = manufacturer_data.get(76)
    if payload is None:
        payload = manufacturer_data.get("76")
    if payload is None:
        return None

    hex_str = _coerce_manufacturer_hex(payload)
    if not hex_str or not hex_str.startswith("0215") or len(hex_str) < 36:
        return None
    return normalize_uuid(hex_str[4:36])


def identify_manufacturer(manufacturer_data: dict[Any, Any] | None) -> str | None:
    """Identify manufacturer name from Bluetooth SIG company ID keys."""
    if not isinstance(manufacturer_data, dict) or not manufacturer_data:
        return None
    company_ids: list[int] = []
    for key in manufacturer_data:
        try:
            company_ids.append(int(key, 16) if isinstance(key, str) and key.startswith("0x") else int(key))
        except (ValueError, TypeError):
            continue
    if not company_ids:
        return None
    if 76 in company_ids:
        cid = 76
    else:
        cid = min(company_ids)
    return MANUFACTURER_NAMES.get(cid, f"0x{cid:04x}")


def load_ha_config(env_path: str | Path = DEFAULT_ENV_PATH) -> tuple[str, str]:
    """Load HA_BASE_URL and HA_ACCESS_TOKEN from env vars or /secrets/env.json."""
    base_url = os.environ.get("HA_BASE_URL", "").strip()
    token = os.environ.get("HA_ACCESS_TOKEN", "").strip()

    path = Path(env_path)
    if (not base_url or not token) and path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to read Home Assistant config from {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"Expected JSON object in {path}, got {type(raw).__name__}")
        if not base_url and isinstance(raw.get("HA_BASE_URL"), str):
            base_url = raw["HA_BASE_URL"].strip()
        if not token and isinstance(raw.get("HA_ACCESS_TOKEN"), str):
            token = raw["HA_ACCESS_TOKEN"].strip()

    missing: list[str] = []
    if not base_url:
        missing.append("HA_BASE_URL")
    if not token:
        missing.append("HA_ACCESS_TOKEN")
    if missing:
        raise ValueError(
            f"Missing Home Assistant configuration ({', '.join(missing)}); "
            f"set environment variables or provide {path}"
        )

    normalized_url = base_url.rstrip("/")
    if not normalized_url.startswith(("http://", "https://", "ws://", "wss://")):
        raise ValueError(f"Invalid HA_BASE_URL scheme: {normalized_url}")
    return normalized_url, token


def build_ws_url(base_url: str) -> str:
    """Convert an HTTP(S) Home Assistant base URL into its /api/websocket endpoint."""
    url = base_url.strip().rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[len("https://"):]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://"):]
    elif not url.startswith(("ws://", "wss://")):
        raise ValueError(f"Unsupported Home Assistant URL scheme: {base_url}")

    if url.endswith("/api/websocket"):
        return url
    return f"{url}/api/websocket"


def extract_known_ibeacons_from_states(states: list[dict[str, Any]]) -> set[str]:
    """Extract active HA Companion *_ble_transmitter iBeacon UUIDs from /api/states."""
    uuids: set[str] = set()
    for entry in states:
        if not isinstance(entry, dict):
            continue
        entity_id = str(entry.get("entity_id", ""))
        if not entity_id.endswith("_ble_transmitter"):
            continue
        if entry.get("state") != "Transmitting":
            continue
        attrs = entry.get("attributes")
        if not isinstance(attrs, dict):
            continue
        raw_id = attrs.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            continue
        uuid_part = raw_id.split("_", 1)[0]
        norm = normalize_uuid(uuid_part)
        if norm:
            uuids.add(norm)
    return uuids


def build_scanner_area_map(
    areas: list[dict[str, Any]],
    devices: list[dict[str, Any]],
    scanner_details: list[dict[str, Any]] | dict[str, Any] | None = None,
) -> dict[str, str]:
    """Map Bluetooth proxy source MAC addresses to Home Assistant area names."""
    area_names: dict[str, str] = {}
    for area in areas:
        if not isinstance(area, dict):
            continue
        area_id = area.get("area_id")
        name = area.get("name")
        if isinstance(area_id, str) and isinstance(name, str) and name.strip():
            area_names[area_id] = name.strip()

    mapping: dict[str, str] = {}
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        area_id = dev.get("area_id")
        area_label = area_names.get(area_id) if isinstance(area_id, str) else None
        fallback_name = dev.get("name_by_user") or dev.get("name")
        label = area_label or (fallback_name.strip() if isinstance(fallback_name, str) and fallback_name.strip() else None)
        if not label:
            continue

        for conn in dev.get("connections") or []:
            if isinstance(conn, (list, tuple)) and len(conn) >= 2 and str(conn[0]).lower() in ("mac", "bluetooth"):
                mapping[normalize_mac(str(conn[1]))] = label
        for ident in dev.get("identifiers") or []:
            if isinstance(ident, (list, tuple)) and len(ident) >= 2 and str(ident[0]).lower() == "bluetooth":
                mapping[normalize_mac(str(ident[1]))] = label

    details_iter: list[dict[str, Any]] = []
    if isinstance(scanner_details, list):
        details_iter = [d for d in scanner_details if isinstance(d, dict)]
    elif isinstance(scanner_details, dict):
        details_iter = [d for d in scanner_details.values() if isinstance(d, dict)]

    for scanner in details_iter:
        source = scanner.get("source")
        if not isinstance(source, str) or not source.strip():
            continue
        src_norm = normalize_mac(source)
        scanner_area = scanner.get("area")
        if isinstance(scanner_area, str) and scanner_area.strip():
            mapping[src_norm] = area_names.get(scanner_area, scanner_area.strip())
        elif src_norm not in mapping:
            name = scanner.get("name")
            if isinstance(name, str) and name.strip():
                mapping[src_norm] = name.strip()

    return mapping


@dataclass
class _DeviceState:
    address: str
    first_seen: float
    last_seen: float
    name: str = ""
    manufacturer: str | None = None
    ibeacon_uuid: str | None = None
    is_known: bool = False
    is_static: bool = False
    baseline_seen: bool = False
    baseline_per_scanner: dict[str, list[int]] = field(default_factory=dict)
    baseline_rooms: set[str] = field(default_factory=set)
    per_scanner: dict[str, deque[tuple[float, int]]] = field(default_factory=dict)
    last_nearest_room: str | None = None
    motion_reason: str | None = None
    motion_detected_at: float | None = None
    moved_during_baseline: bool = False
    was_expired: bool = False


class BleMotionTracker:
    """Deterministic state machine for detecting moving unknown indoor BLE devices."""

    def __init__(
        self,
        rssi_threshold: int = -75,
        min_proxies: int = 2,
        baseline_seconds: float = 120.0,
        rssi_delta_db: float = 10.0,
        static_variance_db: float = 8.0,
        arrival_rssi_threshold: int = -72,
        ttl_seconds: float = 90.0,
        known_ibeacon_uuids: Iterable[str] | None = None,
        known_macs: Iterable[str] | None = None,
        static_macs: Iterable[str] | None = None,
        scanner_areas: dict[str, str] | None = None,
        start_time: float | None = None,
    ) -> None:
        self.rssi_threshold = int(rssi_threshold)
        self.min_proxies = max(1, int(min_proxies))
        self.baseline_seconds = max(0.0, float(baseline_seconds))
        self.rssi_delta_db = float(rssi_delta_db)
        self.static_variance_db = float(static_variance_db)
        self.arrival_rssi_threshold = int(arrival_rssi_threshold)
        self.ttl_seconds = max(1.0, float(ttl_seconds))

        self._start_time: float | None = float(start_time) if start_time is not None else None
        self._baseline_finalized: bool = False
        self._devices: dict[str, _DeviceState] = {}

        self.known_ibeacon_uuids: set[str] = set()
        if known_ibeacon_uuids:
            self.add_known_ibeacon_uuids(known_ibeacon_uuids)

        self.known_macs: set[str] = {normalize_mac(m) for m in (known_macs or ()) if m and m.strip()}
        self.static_macs: set[str] = {normalize_mac(m) for m in (static_macs or ()) if m and m.strip()}
        self.scanner_areas: dict[str, str] = {
            normalize_mac(k): v for k, v in (scanner_areas or {}).items() if k and v
        }

    def add_known_ibeacon_uuids(self, uuids: Iterable[str]) -> None:
        """Add normalized iBeacon UUIDs to the household allowlist."""
        for raw in uuids:
            if not isinstance(raw, str):
                continue
            norm = normalize_uuid(raw)
            if norm:
                self.known_ibeacon_uuids.add(norm)
        for dev in self._devices.values():
            if dev.ibeacon_uuid and dev.ibeacon_uuid in self.known_ibeacon_uuids:
                dev.is_known = True

    def update_scanner_areas(self, scanner_areas: dict[str, str]) -> None:
        """Merge updated proxy source MAC -> area name mappings."""
        for k, v in scanner_areas.items():
            if k and v:
                self.scanner_areas[normalize_mac(k)] = v

    def resolve_room(self, source: str) -> str:
        """Return HA area name for a scanner source MAC, falling back to normalized source."""
        src = normalize_mac(source)
        return self.scanner_areas.get(src, src)

    def is_baseline_complete(self, now: float) -> bool:
        """Return True if the initial baselining window has elapsed."""
        if self._start_time is None:
            return False
        return (now - self._start_time) >= self.baseline_seconds

    def _prune_device(self, dev: _DeviceState, now: float) -> None:
        cutoff = now - self.ttl_seconds
        empty_scanners: list[str] = []
        for src, obs in dev.per_scanner.items():
            while obs and obs[0][0] < cutoff:
                obs.popleft()
            if not obs:
                empty_scanners.append(src)
        for src in empty_scanners:
            del dev.per_scanner[src]

        if dev.motion_detected_at is not None and (now - dev.motion_detected_at) > self.ttl_seconds:
            dev.motion_reason = None
            dev.motion_detected_at = None

    def _finalize_baseline(self, now: float) -> None:
        if self._baseline_finalized or not self.is_baseline_complete(now):
            return
        self._baseline_finalized = True
        for dev in self._devices.values():
            if dev.is_known or dev.is_static or not dev.baseline_seen:
                continue
            if dev.moved_during_baseline or dev.motion_detected_at is not None:
                continue
            total_obs = sum(len(vals) for vals in dev.baseline_per_scanner.values())
            if total_obs < 2 or len(dev.baseline_per_scanner) < self.min_proxies:
                continue
            peak_baseline = max(max(vals) for vals in dev.baseline_per_scanner.values() if vals)
            if peak_baseline < self.rssi_threshold:
                continue
            if len(dev.baseline_rooms) > 1:
                continue
            low_variance = all(
                (max(vals) - min(vals)) <= self.static_variance_db
                for vals in dev.baseline_per_scanner.values()
                if vals
            )
            if low_variance:
                dev.is_static = True
                self.static_macs.add(dev.address)

    def _pick_nearest_scanner(
        self,
        latest_by_scanner: dict[str, int],
        prev_room: str | None,
    ) -> tuple[str, int, str]:
        """Select strongest active proxy; preserve previous room on exact RSSI ties."""
        best_rssi = max(latest_by_scanner.values())
        tied = [s for s, r in latest_by_scanner.items() if r == best_rssi]
        if prev_room is not None:
            for s in tied:
                if self.resolve_room(s) == prev_room:
                    return s, best_rssi, prev_room
        chosen = min(tied)
        return chosen, best_rssi, self.resolve_room(chosen)

    def ingest_advertisement(
        self,
        address: str,
        source: str,
        rssi: int,
        timestamp: float,
        name: str = "",
        manufacturer_data: dict[Any, Any] | None = None,
    ) -> None:
        """Ingest a single BLE advertisement observation."""
        ts = float(timestamp)
        if self._start_time is None:
            self._start_time = ts

        addr = normalize_mac(address)
        src = normalize_mac(source)
        rssi_val = int(rssi)
        ibeacon_uuid = parse_ibeacon_uuid(manufacturer_data)
        mfg = identify_manufacturer(manufacturer_data)

        known_now = addr in self.known_macs or (
            ibeacon_uuid is not None and ibeacon_uuid in self.known_ibeacon_uuids
        )

        dev = self._devices.get(addr)
        if dev is None:
            dev = _DeviceState(
                address=addr,
                first_seen=ts,
                last_seen=ts,
                is_known=known_now,
                is_static=(addr in self.static_macs),
            )
            self._devices[addr] = dev
        else:
            if (ts - dev.last_seen) > self.ttl_seconds:
                dev.was_expired = True
                dev.per_scanner.clear()
                dev.last_nearest_room = None
                dev.motion_reason = None
                dev.motion_detected_at = None
            dev.last_seen = max(dev.last_seen, ts)
            if known_now:
                dev.is_known = True

        if name:
            dev.name = name
        if mfg:
            dev.manufacturer = mfg
        if ibeacon_uuid:
            dev.ibeacon_uuid = ibeacon_uuid
        if addr in self.static_macs:
            dev.is_static = True

        if dev.is_known:
            return

        in_baseline = not self.is_baseline_complete(ts)
        if in_baseline:
            dev.baseline_seen = True
            dev.baseline_per_scanner.setdefault(src, []).append(rssi_val)
        else:
            self._finalize_baseline(ts)

        if dev.is_static:
            return

        obs = dev.per_scanner.setdefault(src, deque())
        obs.append((ts, rssi_val))
        self._prune_device(dev, ts)

        latest_by_scanner = {s: d[-1][1] for s, d in dev.per_scanner.items() if d}
        if not latest_by_scanner:
            return

        proxy_count = len(latest_by_scanner)
        best_scanner, best_rssi, nearest_room = self._pick_nearest_scanner(
            latest_by_scanner,
            dev.last_nearest_room,
        )
        is_indoor = best_rssi >= self.rssi_threshold and proxy_count >= self.min_proxies

        if in_baseline and is_indoor:
            dev.baseline_rooms.add(nearest_room)

        if is_indoor:
            triggered = False

            # (a) Nearest-proxy room handoff
            if dev.last_nearest_room is not None and nearest_room != dev.last_nearest_room:
                dev.motion_reason = "proxy_handoff"
                dev.motion_detected_at = ts
                triggered = True

            # (b) >= rssi_delta_db swing on strongest/peak proxy
            if not triggered:
                candidate_scanners = {best_scanner}
                peak_scanner = max(
                    dev.per_scanner,
                    key=lambda s: max(r for _, r in dev.per_scanner[s]),
                )
                candidate_scanners.add(peak_scanner)
                for cand in candidate_scanners:
                    vals = [r for _, r in dev.per_scanner[cand]]
                    if vals and (max(vals) - min(vals)) >= self.rssi_delta_db:
                        recent_handoff = (
                            dev.motion_reason == "proxy_handoff"
                            and dev.motion_detected_at is not None
                            and (ts - dev.motion_detected_at) <= 15.0
                        )
                        if not recent_handoff:
                            dev.motion_reason = "rssi_delta"
                        dev.motion_detected_at = ts
                        triggered = True
                        break

            # (c) Post-baseline fresh strong indoor arrival
            if (
                not triggered
                and self.is_baseline_complete(ts)
                and (not dev.baseline_seen or dev.was_expired)
                and best_rssi >= self.arrival_rssi_threshold
                and dev.motion_detected_at is None
            ):
                dev.motion_reason = "fresh_arrival"
                dev.motion_detected_at = ts

            if in_baseline and dev.motion_detected_at is not None:
                dev.moved_during_baseline = True

            dev.last_nearest_room = nearest_room

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable summary of active and moving unknown devices."""
        ts = float(now) if now is not None else time.time()
        if self._start_time is None:
            self._start_time = ts
        if self.is_baseline_complete(ts):
            self._finalize_baseline(ts)

        moving_devices: list[dict[str, Any]] = []
        rooms_occupied: dict[str, int] = {}
        total_active_count = 0

        for dev in self._devices.values():
            if dev.is_known:
                continue
            self._prune_device(dev, ts)
            latest_by_scanner = {s: d[-1][1] for s, d in dev.per_scanner.items() if d}
            if not latest_by_scanner:
                continue
            total_active_count += 1

            if dev.is_static or dev.motion_detected_at is None:
                continue
            if (ts - dev.motion_detected_at) > self.ttl_seconds:
                continue

            proxy_count = len(latest_by_scanner)
            _, best_rssi, room = self._pick_nearest_scanner(
                latest_by_scanner,
                dev.last_nearest_room,
            )
            if best_rssi < self.rssi_threshold or proxy_count < self.min_proxies:
                continue

            moving_devices.append(
                {
                    "id": redact_mac(dev.address),
                    "room": room,
                    "best_rssi": best_rssi,
                    "proxy_count": proxy_count,
                    "reason": dev.motion_reason or "unknown",
                    "manufacturer": dev.manufacturer,
                }
            )
            rooms_occupied[room] = rooms_occupied.get(room, 0) + 1

        moving_devices.sort(key=lambda d: (-int(d["best_rssi"]), str(d["id"])))

        return {
            "moving_unknown_count": len(moving_devices),
            "moving_unknown_detected": len(moving_devices) > 0,
            "rooms_occupied": dict(sorted(rooms_occupied.items())),
            "devices": moving_devices,
            "static_count": len(self.static_macs),
            "total_active_count": total_active_count,
            "baseline_complete": self.is_baseline_complete(ts),
        }

    def save_baseline(self, path: str | Path) -> None:
        """Persist learned static MACs to a JSON file."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "saved_at": time.time(),
            "static_macs": sorted(self.static_macs),
        }
        target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def load_baseline(self, path: str | Path) -> int:
        """Load persisted static MACs from a JSON file if it exists."""
        target = Path(path)
        if not target.exists():
            return 0
        raw = json.loads(target.read_text(encoding="utf-8"))
        macs_raw = raw.get("static_macs", []) if isinstance(raw, dict) else []
        loaded: set[str] = set()
        for item in macs_raw:
            if isinstance(item, str) and item.strip():
                loaded.add(normalize_mac(item))
        self.static_macs.update(loaded)
        for dev in self._devices.values():
            if dev.address in self.static_macs:
                dev.is_static = True
        return len(loaded)


class HaBleStreamClient:
    """Async Home Assistant WebSocket & REST client feeding BleMotionTracker."""

    def __init__(
        self,
        base_url: str,
        token: str,
        tracker: BleMotionTracker,
        publish_ha: bool = False,
        state_file: str | Path | None = None,
        publish_interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.ws_url = build_ws_url(self.base_url)
        self.token = token
        self.tracker = tracker
        self.publish_ha = publish_ha
        self.state_file = Path(state_file) if state_file else None
        self.publish_interval = publish_interval
        self._clock = clock
        self._areas: list[dict[str, Any]] = []
        self._devices: list[dict[str, Any]] = []
        self._scanner_details: dict[str, dict[str, Any]] = {}

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    async def fetch_known_ibeacons(self, session: Any) -> set[str]:
        """Discover active HA Companion *_ble_transmitter iBeacon UUIDs via /api/states."""
        async with session.get(
            f"{self.base_url}/api/states",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            resp.raise_for_status()
            states = await resp.json()
        if not isinstance(states, list):
            return set()
        uuids = extract_known_ibeacons_from_states(states)
        self.tracker.add_known_ibeacon_uuids(uuids)
        return uuids

    async def publish_ha_states(self, session: Any, snap: dict[str, Any]) -> None:
        """Publish binary_sensor and count sensor states to Home Assistant."""
        timeout = aiohttp.ClientTimeout(total=10)
        headers = self._headers()
        payloads = [
            (
                "binary_sensor.ble_unknown_moving_device",
                {
                    "state": "on" if snap["moving_unknown_detected"] else "off",
                    "attributes": {
                        "device_class": "motion",
                        "friendly_name": "BLE Unknown Moving Device",
                        "moving_unknown_count": snap["moving_unknown_count"],
                        "rooms_occupied": snap["rooms_occupied"],
                        "devices": snap["devices"],
                        "static_count": snap["static_count"],
                        "total_active_count": snap["total_active_count"],
                        "baseline_complete": snap["baseline_complete"],
                    },
                },
            ),
            (
                "sensor.ble_unknown_moving_count",
                {
                    "state": str(snap["moving_unknown_count"]),
                    "attributes": {
                        "friendly_name": "BLE Unknown Moving Device Count",
                        "unit_of_measurement": "devices",
                        "state_class": "measurement",
                        "rooms_occupied": snap["rooms_occupied"],
                        "devices": snap["devices"],
                        "baseline_complete": snap["baseline_complete"],
                    },
                },
            ),
        ]
        for entity_id, body in payloads:
            async with session.post(
                f"{self.base_url}/api/states/{entity_id}",
                headers=headers,
                json=body,
                timeout=timeout,
            ) as resp:
                resp.raise_for_status()

    def _apply_scanner_event(self, event: dict[str, Any]) -> None:
        adds = event.get("add")
        if isinstance(adds, list):
            for item in adds:
                if isinstance(item, dict) and isinstance(item.get("source"), str):
                    self._scanner_details[normalize_mac(item["source"])] = item
        elif isinstance(adds, dict):
            for src, item in adds.items():
                if isinstance(item, dict):
                    merged = dict(item)
                    merged.setdefault("source", src)
                    self._scanner_details[normalize_mac(str(merged["source"]))] = merged

        removes = event.get("remove")
        if isinstance(removes, list):
            for item in removes:
                src = item.get("source") if isinstance(item, dict) else item
                if isinstance(src, str):
                    self._scanner_details.pop(normalize_mac(src), None)

        self.tracker.update_scanner_areas(
            build_scanner_area_map(self._areas, self._devices, self._scanner_details)
        )

    async def _send_ws_command(
        self,
        ws: Any,
        msg_id: int,
        msg_type: str,
        buffered_events: list[dict[str, Any]],
    ) -> Any:
        await ws.send_json({"id": msg_id, "type": msg_type})
        while True:
            msg = await ws.receive_json()
            if msg.get("id") == msg_id and msg.get("type") == "result":
                if not msg.get("success", False):
                    err = msg.get("error", {})
                    raise RuntimeError(f"HA WebSocket {msg_type} failed: {err}")
                return msg.get("result")
            if msg.get("type") == "event":
                buffered_events.append(msg)

    async def run_once(self, duration: float | None = None) -> dict[str, Any]:
        """Connect to Home Assistant, stream BLE advertisements, and return final snapshot."""
        if aiohttp is None:
            raise RuntimeError("aiohttp is required to run HaBleStreamClient")

        if self.state_file and self.state_file.exists():
            self.tracker.load_baseline(self.state_file)

        deadline = (self._clock() + duration) if duration is not None else None
        last_publish_sig: tuple[bool, int, tuple[tuple[str, int], ...]] | None = None
        last_publish_ts = -1e9
        baseline_saved = False

        async with aiohttp.ClientSession() as session:
            known_uuids = await self.fetch_known_ibeacons(session)
            LOGGER.info("Discovered %d active HA Companion BLE transmitter UUIDs", len(known_uuids))

            async with session.ws_connect(self.ws_url, heartbeat=30.0) as ws:
                hello = await ws.receive_json()
                if hello.get("type") != "auth_required":
                    raise RuntimeError(f"Unexpected HA WebSocket greeting: {hello}")

                await ws.send_json({"type": "auth", "access_token": self.token})
                auth_resp = await ws.receive_json()
                if auth_resp.get("type") != "auth_ok":
                    raise RuntimeError(f"HA WebSocket authentication failed: {auth_resp}")

                buffered_events: list[dict[str, Any]] = []
                areas_res = await self._send_ws_command(ws, 1, "config/area_registry/list", buffered_events)
                devices_res = await self._send_ws_command(ws, 2, "config/device_registry/list", buffered_events)
                self._areas = areas_res if isinstance(areas_res, list) else []
                self._devices = devices_res if isinstance(devices_res, list) else []
                self.tracker.update_scanner_areas(build_scanner_area_map(self._areas, self._devices))

                scanner_sub_id = 3
                await self._send_ws_command(
                    ws,
                    scanner_sub_id,
                    "bluetooth/subscribe_scanner_details",
                    buffered_events,
                )

                adv_sub_id = 4
                await self._send_ws_command(
                    ws,
                    adv_sub_id,
                    "bluetooth/subscribe_advertisements",
                    buffered_events,
                )

                def _handle_event(msg: dict[str, Any]) -> None:
                    ev = msg.get("event")
                    if not isinstance(ev, dict):
                        return
                    if msg.get("id") == scanner_sub_id:
                        self._apply_scanner_event(ev)
                    elif msg.get("id") == adv_sub_id:
                        now_ts = self._clock()
                        for ad in ev.get("add") or []:
                            if not isinstance(ad, dict):
                                continue
                            addr = ad.get("address")
                            src = ad.get("source")
                            rssi = ad.get("rssi")
                            if not isinstance(addr, str) or not isinstance(src, str) or rssi is None:
                                continue
                            self.tracker.ingest_advertisement(
                                address=addr,
                                source=src,
                                rssi=int(rssi),
                                timestamp=now_ts,
                                name=str(ad.get("name") or ""),
                                manufacturer_data=ad.get("manufacturer_data"),
                            )

                for ev_msg in buffered_events:
                    _handle_event(ev_msg)

                while True:
                    now_ts = self._clock()
                    if deadline is not None and now_ts >= deadline:
                        break

                    wait_timeout = 1.0
                    if deadline is not None:
                        wait_timeout = max(0.05, min(1.0, deadline - now_ts))

                    try:
                        ws_msg = await asyncio.wait_for(ws.receive(), timeout=wait_timeout)
                    except TimeoutError:
                        ws_msg = None

                    if ws_msg is not None:
                        if ws_msg.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(ws_msg.data)
                            if payload.get("type") == "event":
                                _handle_event(payload)
                        elif ws_msg.type in (
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            raise ConnectionError(f"HA WebSocket closed: {ws_msg.type}")

                    now_ts = self._clock()
                    snap = self.tracker.snapshot(now_ts)

                    if self.state_file and snap["baseline_complete"] and not baseline_saved:
                        self.tracker.save_baseline(self.state_file)
                        baseline_saved = True

                    if self.publish_ha:
                        sig = (
                            bool(snap["moving_unknown_detected"]),
                            int(snap["moving_unknown_count"]),
                            tuple(sorted(snap["rooms_occupied"].items())),
                        )
                        if sig != last_publish_sig or (now_ts - last_publish_ts) >= self.publish_interval:
                            await self.publish_ha_states(session, snap)
                            last_publish_sig = sig
                            last_publish_ts = now_ts

            final_snap = self.tracker.snapshot(self._clock())
            if self.state_file and final_snap["static_count"] > 0:
                self.tracker.save_baseline(self.state_file)
            if self.publish_ha:
                await self.publish_ha_states(session, final_snap)
            return final_snap

    async def run_daemon(self) -> None:
        """Continuously stream BLE advertisements with exponential reconnect backoff."""
        backoff = 2.0
        recoverable: tuple[type[BaseException], ...] = (
            OSError,
            RuntimeError,
            TimeoutError,
            ValueError,
        )
        if aiohttp is not None:
            recoverable = (*recoverable, aiohttp.ClientError)
        while True:
            started = self._clock()
            try:
                await self.run_once(duration=None)
            except asyncio.CancelledError:
                if self.state_file and self.tracker.static_macs:
                    self.tracker.save_baseline(self.state_file)
                raise
            except recoverable as exc:
                elapsed = self._clock() - started
                if elapsed >= 30.0:
                    backoff = 2.0
                LOGGER.warning("BLE stream disconnected (%s); reconnecting in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 2.0)


def format_human_summary(snap: dict[str, Any]) -> str:
    """Render a concise human-readable summary of a tracker snapshot."""
    status = "DETECTED" if snap["moving_unknown_detected"] else "CLEAR"
    rooms = ", ".join(f"{r}: {c}" for r, c in snap["rooms_occupied"].items()) or "none"
    lines = [
        (
            f"BLE Motion Status: {status} | moving_unknown={snap['moving_unknown_count']} | "
            f"rooms=[{rooms}] | static={snap['static_count']} | "
            f"active={snap['total_active_count']} | baseline_complete={snap['baseline_complete']}"
        )
    ]
    for dev in snap["devices"]:
        mfg = dev.get("manufacturer") or "Unknown"
        lines.append(
            f"  - {dev['id']} room={dev['room']} rssi={dev['best_rssi']} "
            f"proxies={dev['proxy_count']} reason={dev['reason']} mfg={mfg}"
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Prototype anonymous unknown-BLE moving device detector via Home Assistant."
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--observe",
        type=float,
        metavar="SECONDS",
        help="Observe live HA BLE stream for N seconds and print summary.",
    )
    mode_group.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuously with automatic WebSocket reconnect backoff.",
    )
    parser.add_argument(
        "--publish-ha",
        action="store_true",
        help="Publish binary_sensor.ble_unknown_moving_device and sensor.ble_unknown_moving_count to HA.",
    )
    parser.add_argument(
        "--baseline-seconds",
        type=float,
        default=120.0,
        help="Initial auto-baselining duration in seconds (default: 120.0).",
    )
    parser.add_argument(
        "--rssi-threshold",
        type=int,
        default=-75,
        help="Minimum best RSSI in dBm for indoor classification (default: -75).",
    )
    parser.add_argument(
        "--min-proxies",
        type=int,
        default=2,
        help="Minimum distinct ESPHome proxies required for indoor gating (default: 2).",
    )
    parser.add_argument(
        "--delta-db",
        type=float,
        default=10.0,
        help="Minimum RSSI swing in dB on strongest proxy to flag motion (default: 10.0).",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=float,
        default=90.0,
        help="Device observation & motion expiration TTL in seconds (default: 90.0).",
    )
    parser.add_argument(
        "--state-file",
        type=str,
        default=None,
        help="Optional JSON file path to load/save learned static baseline MACs.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        base_url, token = load_ha_config()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    tracker = BleMotionTracker(
        rssi_threshold=args.rssi_threshold,
        min_proxies=args.min_proxies,
        baseline_seconds=args.baseline_seconds,
        rssi_delta_db=args.delta_db,
        ttl_seconds=args.ttl_seconds,
    )
    client = HaBleStreamClient(
        base_url=base_url,
        token=token,
        tracker=tracker,
        publish_ha=args.publish_ha,
        state_file=args.state_file,
    )

    if args.observe is not None:
        snap = asyncio.run(client.run_once(duration=max(0.1, float(args.observe))))
        print(format_human_summary(snap))
        print(json.dumps(snap, indent=2))
        return 0

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(client.run_daemon())

    def _stop(*_args: Any) -> None:
        task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:  # pragma: no cover
            pass

    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
