"""Deploy 3D floorplan collapsed unknown-BLE room pills in the Presence lens to Home Assistant.

Steps executed in deploy mode:
1. Fetch live brock-house-cycles-card.js from Host 1 (or read --input) and back it up
   locally to /workspace/scratch/brock-house-cycles-card.unknown-ble-presence.backup.js.
2. Idempotently patch brock-house-cycles-card.js with marker-delimited CSS & JS blocks:
   - /* UNKNOWN_BLE_PRESENCE_CSS_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_CSS_END */
   - /* UNKNOWN_BLE_PRESENCE_HELPER_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_HELPER_END */
   - /* UNKNOWN_BLE_PRESENCE_LISTENERS_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_LISTENERS_END */
   - /* UNKNOWN_BLE_PRESENCE_SIG_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_SIG_END */
   - /* UNKNOWN_BLE_PRESENCE_QUICKBAR_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_QUICKBAR_END */
   - /* UNKNOWN_BLE_PRESENCE_PINS_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_PINS_END */
   - /* UNKNOWN_BLE_PRESENCE_MODAL_BEGIN */ .. /* UNKNOWN_BLE_PRESENCE_MODAL_END */
3. Validate patched JS syntax via `node --check`.
4. Deploy updated JS card to Host 1 Volume 2 NVMe, bump the HA Lovelace
   resource cache-buster via WebSocket, and verify HTTP 200 and live content.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(1, str(_TOOLS_DIR))

from tools.deploy_oven_meater_popup import (
    _http_get,
    _replace_or_insert_block,
    _ws_lovelace_resources,
    deploy_card_to_host1,
    fetch_live_card_and_backup,
    resolve_ha_credentials,
    update_lovelace_resource_cache_buster,
    validate_js_syntax,
)

BACKUP_CARD_PATH = Path("/workspace/scratch/brock-house-cycles-card.unknown-ble-presence.backup.js")

CSS_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_CSS_BEGIN */"
CSS_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_CSS_END */"
HELPER_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_HELPER_BEGIN */"
HELPER_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_HELPER_END */"
LISTENERS_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_LISTENERS_BEGIN */"
LISTENERS_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_LISTENERS_END */"
SIG_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_SIG_BEGIN */"
SIG_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_SIG_END */"
QUICKBAR_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_QUICKBAR_BEGIN */"
QUICKBAR_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_QUICKBAR_END */"
PINS_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_PINS_BEGIN */"
PINS_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_PINS_END */"
MODAL_BEGIN_MARKER = "/* UNKNOWN_BLE_PRESENCE_MODAL_BEGIN */"
MODAL_END_MARKER = "/* UNKNOWN_BLE_PRESENCE_MODAL_END */"

REQUIRED_MARKERS: tuple[str, ...] = (
    CSS_BEGIN_MARKER,
    CSS_END_MARKER,
    HELPER_BEGIN_MARKER,
    HELPER_END_MARKER,
    LISTENERS_BEGIN_MARKER,
    LISTENERS_END_MARKER,
    SIG_BEGIN_MARKER,
    SIG_END_MARKER,
    QUICKBAR_BEGIN_MARKER,
    QUICKBAR_END_MARKER,
    PINS_BEGIN_MARKER,
    PINS_END_MARKER,
    MODAL_BEGIN_MARKER,
    MODAL_END_MARKER,
)

UNKNOWN_BLE_PRESENCE_CSS = """        /* UNKNOWN_BLE_PRESENCE_CSS_BEGIN */
        @keyframes unknownBlePulse {
          0%, 100% {
            transform: translate(-50%, -50%) scale(1);
            box-shadow: 0 0 14px rgba(248, 113, 113, 0.45), 0 4px 12px rgba(0, 0, 0, 0.52);
          }
          50% {
            transform: translate(-50%, -50%) scale(1.06);
            box-shadow: 0 0 22px rgba(248, 113, 113, 0.78), 0 5px 15px rgba(0, 0, 0, 0.56);
          }
        }
        @keyframes unknownBleChipPulse {
          0%, 100% {
            box-shadow: 0 0 0 0 rgba(248, 113, 113, 0.35);
          }
          50% {
            box-shadow: 0 0 12px 2px rgba(248, 113, 113, 0.55);
          }
        }
        .unknown-ble-pill {
          position: absolute;
          transform: translate(-50%, -50%);
          pointer-events: auto;
          z-index: 21;
          display: inline-flex;
          align-items: center;
          gap: 4px;
          padding: 3.5px 8.5px 3.5px 6.5px;
          border-radius: 999px;
          background: rgba(34, 24, 8, 0.94);
          border: 1.5px solid rgba(251, 191, 36, 0.85);
          color: #fef3c7;
          font-family: inherit;
          font-size: 11px;
          font-weight: 800;
          line-height: 1.1;
          letter-spacing: 0.01em;
          white-space: nowrap;
          cursor: pointer;
          box-shadow: 0 0 14px rgba(251, 191, 36, 0.28), 0 4px 12px rgba(0, 0, 0, 0.48);
          transition: transform 0.14s ease, border-color 0.16s ease, box-shadow 0.16s ease;
        }
        .unknown-ble-pill:hover {
          transform: translate(-50%, -50%) scale(1.08);
          border-color: rgba(253, 224, 71, 0.98);
          z-index: 24;
        }
        .unknown-ble-pill .ub-icon {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          width: 13px;
          height: 13px;
          color: #fbbf24;
          flex-shrink: 0;
        }
        .unknown-ble-pill .ub-icon svg {
          width: 13px;
          height: 13px;
          display: block;
        }
        .unknown-ble-pill.alert-mode {
          background: rgba(62, 14, 18, 0.96);
          border-color: rgba(248, 113, 113, 0.95);
          color: #fee2e2;
          animation: unknownBlePulse 1.8s ease-in-out infinite;
        }
        .unknown-ble-pill.alert-mode .ub-icon {
          color: #fca5a5;
        }
        .stage.exploded .unknown-ble-pill {
          padding: 2.5px 7px 2.5px 5.5px;
          font-size: 10px;
          gap: 3px;
        }
        .stage.exploded .unknown-ble-pill .ub-icon,
        .stage.exploded .unknown-ble-pill .ub-icon svg {
          width: 11px;
          height: 11px;
        }
        .pres-chip.unknown-ble-chip {
          border-color: rgba(251, 191, 36, 0.55);
          background: rgba(245, 158, 11, 0.16);
          color: #fef3c7;
        }
        .pres-chip.unknown-ble-chip:hover {
          background: rgba(245, 158, 11, 0.28);
          border-color: rgba(253, 224, 71, 0.85);
        }
        .pres-chip.unknown-ble-chip .ub-chip-dot {
          width: 7px;
          height: 7px;
          border-radius: 50%;
          background: #fbbf24;
          box-shadow: 0 0 6px rgba(251, 191, 36, 0.75);
          flex-shrink: 0;
        }
        .pres-chip.unknown-ble-chip .ub-chip-icon {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          width: 13px;
          height: 13px;
          color: #fcd34d;
        }
        .pres-chip.unknown-ble-chip .ub-chip-icon svg {
          width: 13px;
          height: 13px;
        }
        .pres-chip.unknown-ble-chip.alert-mode {
          border-color: rgba(248, 113, 113, 0.86);
          background: rgba(220, 38, 38, 0.24);
          color: #fee2e2;
          animation: unknownBleChipPulse 1.8s ease-in-out infinite;
        }
        .pres-chip.unknown-ble-chip.alert-mode .ub-chip-dot {
          background: #f87171;
          box-shadow: 0 0 8px rgba(248, 113, 113, 0.9);
        }
        .pres-chip.unknown-ble-chip.alert-mode .ub-chip-icon {
          color: #fca5a5;
        }
        .pm-unknown-section {
          margin-top: 4px;
          border-radius: 14px;
          border: 1px solid rgba(251, 191, 36, 0.35);
          background: rgba(245, 158, 11, 0.07);
          overflow: hidden;
        }
        .pm-unknown-section.focused {
          border-color: rgba(251, 191, 36, 0.78);
          box-shadow: 0 0 18px rgba(245, 158, 11, 0.16);
        }
        .pm-unknown-section.alert-mode {
          border-color: rgba(248, 113, 113, 0.62);
          background: rgba(220, 38, 38, 0.10);
        }
        .pm-unknown-section.alert-mode.focused {
          border-color: rgba(248, 113, 113, 0.92);
          box-shadow: 0 0 18px rgba(248, 113, 113, 0.24);
        }
        .pm-unknown-toggle {
          width: 100%;
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 10px 12px;
          background: transparent;
          border: none;
          color: #fef3c7;
          font-family: inherit;
          font-size: 12.5px;
          font-weight: 700;
          cursor: pointer;
          text-align: left;
        }
        .pm-unknown-section.alert-mode .pm-unknown-toggle {
          color: #fee2e2;
        }
        .pm-unknown-toggle-left {
          display: inline-flex;
          align-items: center;
          gap: 8px;
          min-width: 0;
          flex-wrap: wrap;
        }
        .pm-unknown-badge {
          font-size: 11px;
          font-weight: 800;
          padding: 2px 8px;
          border-radius: 999px;
          background: rgba(251, 191, 36, 0.20);
          border: 1px solid rgba(251, 191, 36, 0.50);
          color: #fde68a;
        }
        .pm-unknown-section.alert-mode .pm-unknown-badge {
          background: rgba(248, 113, 113, 0.24);
          border-color: rgba(248, 113, 113, 0.65);
          color: #fecaca;
        }
        .pm-unknown-alert-pill {
          font-size: 10.5px;
          font-weight: 800;
          text-transform: uppercase;
          letter-spacing: 0.04em;
          padding: 2px 7px;
          border-radius: 999px;
          background: rgba(239, 68, 68, 0.30);
          border: 1px solid rgba(248, 113, 113, 0.72);
          color: #fee2e2;
        }
        .pm-unknown-chev {
          font-size: 12px;
          opacity: 0.85;
          flex-shrink: 0;
        }
        .pm-unknown-list {
          display: flex;
          flex-direction: column;
          gap: 6px;
          padding: 0 10px 10px;
        }
        .pm-unknown-item {
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 8px 10px;
          border-radius: 10px;
          background: rgba(15, 23, 42, 0.56);
          border: 1px solid rgba(148, 163, 184, 0.16);
        }
        .pm-unknown-item-main {
          display: flex;
          flex-direction: column;
          gap: 2px;
          min-width: 0;
        }
        .pm-unknown-room {
          font-size: 12.5px;
          font-weight: 700;
          color: #fde68a;
        }
        .pm-unknown-section.alert-mode .pm-unknown-room {
          color: #fecaca;
        }
        .pm-unknown-meta {
          font-size: 11px;
          color: #cbd5e1;
        }
        .pm-unknown-id {
          font-size: 10.5px;
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          color: #94a3b8;
          flex-shrink: 0;
        }
        /* Day-theme light mode overrides */
        .shell.day-theme .unknown-ble-pill {
          background: rgba(255, 251, 235, 0.96);
          border-color: rgba(217, 119, 6, 0.90);
          color: #92400e;
          box-shadow: 0 3px 12px rgba(20, 38, 62, 0.20), 0 0 10px rgba(245, 158, 11, 0.25);
        }
        .shell.day-theme .unknown-ble-pill .ub-icon {
          color: #d97706;
        }
        .shell.day-theme .unknown-ble-pill.alert-mode {
          background: rgba(254, 242, 242, 0.97);
          border-color: rgba(220, 38, 38, 0.92);
          color: #991b1b;
        }
        .shell.day-theme .unknown-ble-pill.alert-mode .ub-icon {
          color: #dc2626;
        }
        .shell.day-theme .pres-chip.unknown-ble-chip {
          background: rgba(245, 158, 11, 0.16);
          border-color: rgba(217, 119, 6, 0.45);
          color: #92400e;
        }
        .shell.day-theme .pres-chip.unknown-ble-chip:hover {
          background: rgba(245, 158, 11, 0.26);
        }
        .shell.day-theme .pres-chip.unknown-ble-chip .ub-chip-dot {
          background: #d97706;
        }
        .shell.day-theme .pres-chip.unknown-ble-chip .ub-chip-icon {
          color: #b45309;
        }
        .shell.day-theme .pres-chip.unknown-ble-chip.alert-mode {
          background: rgba(239, 68, 68, 0.16);
          border-color: rgba(220, 38, 38, 0.65);
          color: #991b1b;
        }
        .shell.day-theme .pres-chip.unknown-ble-chip.alert-mode .ub-chip-dot {
          background: #dc2626;
        }
        .shell.day-theme .pres-chip.unknown-ble-chip.alert-mode .ub-chip-icon {
          color: #b91c1c;
        }
        .shell.day-theme .pm-unknown-section {
          background: rgba(254, 243, 199, 0.45);
          border-color: rgba(217, 119, 6, 0.38);
        }
        .shell.day-theme .pm-unknown-section.alert-mode {
          background: rgba(254, 226, 226, 0.55);
          border-color: rgba(220, 38, 38, 0.52);
        }
        .shell.day-theme .pm-unknown-toggle {
          color: #78350f;
        }
        .shell.day-theme .pm-unknown-section.alert-mode .pm-unknown-toggle {
          color: #7f1d1d;
        }
        .shell.day-theme .pm-unknown-badge {
          background: rgba(217, 119, 6, 0.16);
          border-color: rgba(217, 119, 6, 0.45);
          color: #92400e;
        }
        .shell.day-theme .pm-unknown-section.alert-mode .pm-unknown-badge {
          background: rgba(220, 38, 38, 0.16);
          border-color: rgba(220, 38, 38, 0.50);
          color: #991b1b;
        }
        .shell.day-theme .pm-unknown-item {
          background: rgba(255, 255, 255, 0.78);
          border-color: rgba(30, 50, 74, 0.14);
        }
        .shell.day-theme .pm-unknown-room {
          color: #92400e;
        }
        .shell.day-theme .pm-unknown-section.alert-mode .pm-unknown-room {
          color: #991b1b;
        }
        .shell.day-theme .pm-unknown-meta {
          color: #334155;
        }
        .shell.day-theme .pm-unknown-id {
          color: #64748b;
        }
        /* UNKNOWN_BLE_PRESENCE_CSS_END */"""

UNKNOWN_BLE_PRESENCE_HELPER_JS = """  /* UNKNOWN_BLE_PRESENCE_HELPER_BEGIN */
  _escUnknownBle(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  _unknownBleRadarSvg() {
    return '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12,2A10,10 0 0,0 2,12A10,10 0 0,0 12,22A10,10 0 0,0 22,12C22,9.8 21.3,7.7 20,6L18.5,7.4C19.4,8.7 20,10.3 20,12A8,8 0 0,1 12,20A8,8 0 0,1 4,12A8,8 0 0,1 12,4C13.7,4 15.3,4.6 16.6,5.5L18,4C16.3,2.7 14.2,2 12,2M12,6A6,6 0 0,0 6,12A6,6 0 0,0 12,18A6,6 0 0,0 18,12H16A4,4 0 0,1 12,16A4,4 0 0,1 8,12A4,4 0 0,1 12,8V6M12,10A2,2 0 0,0 10,12A2,2 0 0,0 12,14A2,2 0 0,0 14,12A2,2 0 0,0 12,10Z"/></svg>';
  }

  _normalizeUnknownBleRoom(rawRoom) {
    const raw = String(rawRoom || "").trim();
    if (!raw || ["unknown", "unavailable", "none", "away", "not_home"].includes(raw.toLowerCase())) {
      return null;
    }
    const strippedKey =
      typeof this._normalizeAreaKey === "function"
        ? this._normalizeAreaKey(raw)
        : raw.toLowerCase().replace(/['’]/g, "").replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
    const underscoreKey = raw.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
    const coordsMap = (typeof BERMUDA_CONFIG !== "undefined" && BERMUDA_CONFIG?.areaCoords) || {};
    let coord = coordsMap[strippedKey] || coordsMap[underscoreKey] || null;
    if (!coord && typeof this._resolveAreaCoord === "function") {
      coord = this._resolveAreaCoord(raw);
    }
    if (!coord) {
      for (const [k, v] of Object.entries(coordsMap)) {
        if (underscoreKey && (underscoreKey.includes(k) || k.includes(underscoreKey))) {
          coord = v;
          break;
        }
      }
    }
    if (coord) {
      const label = coord.label || raw;
      const canonSlug = label.toLowerCase().replace(/['’]/g, "").replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
      return {
        key: `${coord.floorId || "unknown"}:${canonSlug || strippedKey || underscoreKey}`,
        label,
        floorId: coord.floorId || null,
        x: Number.isFinite(Number(coord.x)) ? Number(coord.x) : null,
        y: Number.isFinite(Number(coord.y)) ? Number(coord.y) : null,
      };
    }
    return {
      key: strippedKey || underscoreKey || "unknown",
      label: raw,
      floorId: null,
      x: null,
      y: null,
    };
  }

  _collectUnknownBlePresence() {
    const states = this._hass?.states || {};
    const binSt = states["binary_sensor.ble_unknown_moving_device"];
    const cntSt = states["sensor.ble_unknown_moving_count"];
    const binAttrs = binSt?.attributes || {};
    const cntAttrs = cntSt?.attributes || {};

    const ryanAway = String(states["person.ryan_brock"]?.state || "").toLowerCase() === "not_home";
    const emilyAway = String(states["person.emily_brock"]?.state || "").toLowerCase() === "not_home";
    const localHour = new Date().getHours();
    const alertMode = (ryanAway && emilyAway) || localHour >= 23 || localHour < 6;

    const rawBaseline = cntAttrs.baseline_complete ?? binAttrs.baseline_complete;
    const baselineComplete = rawBaseline === undefined ? true : Boolean(rawBaseline);

    const parseNumeric = (val) => {
      if (val === undefined || val === null || val === "") return null;
      const n = Number(val);
      return Number.isFinite(n) ? n : null;
    };

    const rawDevices = Array.isArray(cntAttrs.devices)
      ? cntAttrs.devices
      : Array.isArray(binAttrs.devices)
        ? binAttrs.devices
        : [];
    const devices = rawDevices
      .filter((d) => d && typeof d === "object")
      .map((d) => {
        const roomName = String(d.room || "Unknown").trim() || "Unknown";
        const roomInfo = this._normalizeUnknownBleRoom(roomName);
        return {
          id: String(d.id || d.mac || "unknown"),
          room: roomInfo ? roomInfo.label : roomName,
          rawRoom: roomName,
          roomInfo,
          best_rssi: parseNumeric(d.best_rssi),
          proxy_count: parseNumeric(d.proxy_count),
          reason: String(d.reason || "").trim(),
          manufacturer: String(d.manufacturer || "").trim(),
        };
      });

    const rawRoomsOccupied =
      cntAttrs.rooms_occupied && typeof cntAttrs.rooms_occupied === "object" && !Array.isArray(cntAttrs.rooms_occupied)
        ? cntAttrs.rooms_occupied
        : binAttrs.rooms_occupied && typeof binAttrs.rooms_occupied === "object" && !Array.isArray(binAttrs.rooms_occupied)
          ? binAttrs.rooms_occupied
          : null;

    let count = parseNumeric(cntSt?.state);
    if (count === null) count = parseNumeric(cntAttrs.moving_unknown_count);
    if (count === null) count = parseNumeric(binAttrs.moving_unknown_count);
    if (binSt?.state === "off" && (count === null || count === 0)) {
      count = 0;
    } else if (count !== null) {
      count = Math.max(0, Math.round(count));
    } else if (binSt?.state === "on") {
      const roomSum = rawRoomsOccupied
        ? Object.values(rawRoomsOccupied).reduce((acc, v) => acc + Math.max(0, Math.round(Number(v) || 0)), 0)
        : 0;
      count = devices.length || roomSum || 1;
    } else {
      count = 0;
    }

    if (count === 0) {
      return { count: 0, rooms: [], devices: [], alertMode, baselineComplete };
    }

    const roomMap = new Map();
    const addRoomCount = (roomName, addCnt) => {
      const n = Math.max(0, Math.round(Number(addCnt) || 0));
      if (n <= 0) return;
      const norm = this._normalizeUnknownBleRoom(roomName) || {
        key: String(roomName || "unknown").toLowerCase().replace(/[^a-z0-9]+/g, "_") || "unknown",
        label: String(roomName || "Unknown").trim() || "Unknown",
        floorId: null,
        x: null,
        y: null,
      };
      const prev = roomMap.get(norm.key);
      if (prev) {
        prev.count += n;
      } else {
        roomMap.set(norm.key, { ...norm, count: n });
      }
    };

    if (rawRoomsOccupied && Object.keys(rawRoomsOccupied).length > 0) {
      for (const [rmName, rmCnt] of Object.entries(rawRoomsOccupied)) {
        addRoomCount(rmName, rmCnt);
      }
    }
    if (roomMap.size === 0 && devices.length > 0) {
      for (const d of devices) {
        addRoomCount(d.rawRoom || d.room, 1);
      }
    }

    return {
      count,
      rooms: Array.from(roomMap.values()),
      devices,
      alertMode,
      baselineComplete,
    };
  }

  _pickUnknownBlePillPosition(room, occupiedCoords) {
    const candidates = [
      [5.5, -4.5],
      [-5.5, -4.5],
      [5.5, 4.5],
      [-5.5, 4.5],
      [0, -7.5],
      [7.5, 0],
    ];
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
    for (const [dx, dy] of candidates) {
      const cx = clamp(room.x + dx, 8, 92);
      const cy = clamp(room.y + dy, 12, 88);
      const collides = (occupiedCoords || []).some((pt) => Math.hypot(pt.x - cx, pt.y - cy) < 5.2);
      if (!collides) {
        return { x: cx, y: cy };
      }
    }
    return {
      x: clamp(room.x + 5.5, 8, 92),
      y: clamp(room.y - 4.5, 12, 88),
    };
  }

  _renderUnknownBleFloorPins(floorId, unknownBle, occupiedCoords = []) {
    if (!unknownBle || unknownBle.count <= 0) return "";
    const floorRooms = (unknownBle.rooms || []).filter(
      (rm) => rm.floorId === floorId && rm.x !== null && rm.y !== null && rm.count > 0
    );
    if (floorRooms.length === 0) return "";
    const placed = [...occupiedCoords];
    const iconSvg = this._unknownBleRadarSvg();
    return floorRooms
      .map((rm) => {
        const pos = this._pickUnknownBlePillPosition(rm, placed);
        placed.push(pos);
        const cls = `unknown-ble-pill${unknownBle.alertMode ? " alert-mode" : ""}`;
        const titleTxt = `${rm.count} Unknown Moving BLE in ${rm.label}${unknownBle.alertMode ? " (Alert Mode)" : ""}`;
        return `
          <button class="${cls}" data-pres-open="unknown_ble" data-unknown-room="${this._escUnknownBle(rm.key)}" style="left:${pos.x.toFixed(1)}%;top:${pos.y.toFixed(1)}%;" title="${this._escUnknownBle(titleTxt)}" aria-label="${this._escUnknownBle(titleTxt)}">
            <span class="ub-icon">${iconSvg}</span>
            <span class="ub-count">+${rm.count}?</span>
          </button>
        `;
      })
      .join("");
  }

  _renderUnknownBleQuickChip(unknownBle) {
    if (!unknownBle || unknownBle.count <= 0) return "";
    const rooms = unknownBle.rooms || [];
    let labelTxt = `${unknownBle.count} Unknown`;
    if (unknownBle.alertMode) {
      labelTxt = `⚠️ ${unknownBle.count} Unknown`;
    } else if (rooms.length === 1) {
      labelTxt = `${unknownBle.count} Unknown · ${rooms[0].label}`;
    } else if (rooms.length > 1) {
      labelTxt = `${unknownBle.count} Unknown · ${rooms.length} Rooms`;
    }
    const roomSummary = rooms.map((r) => `${r.label} (${r.count})`).join(", ");
    const titleTxt = roomSummary
      ? `Unknown Moving BLE: ${roomSummary}${unknownBle.alertMode ? " — Alert Mode" : ""}`
      : `Unknown Moving BLE (${unknownBle.count})`;
    const cls = `pres-chip unknown-ble-chip${unknownBle.alertMode ? " alert-mode" : ""}`;
    return `
      <button class="${cls}" data-pres-open="unknown_ble" title="${this._escUnknownBle(titleTxt)}">
        <span class="ub-chip-dot"></span>
        <span class="ub-chip-icon">${this._unknownBleRadarSvg()}</span>
        <span>${this._escUnknownBle(labelTxt)}</span>
      </button>
    `;
  }

  _renderUnknownBleModalSection() {
    const unknownBle = this._collectUnknownBlePresence();
    if (!unknownBle || unknownBle.count <= 0) return "";
    const collapsed = Boolean(this._unknownBleCollapsed);
    const focused = this._activePresenceId === "unknown_ble";
    const secCls = [
      "pm-unknown-section",
      unknownBle.alertMode ? "alert-mode" : "",
      focused ? "focused" : "",
      collapsed ? "collapsed" : "",
    ]
      .filter(Boolean)
      .join(" ");

    let listHtml = "";
    if (!collapsed) {
      if (unknownBle.devices.length > 0) {
        const items = unknownBle.devices
          .map((d) => {
            const parts = [];
            if (d.best_rssi !== null) parts.push(`${Math.round(d.best_rssi)} dBm`);
            if (d.proxy_count !== null) {
              parts.push(`${d.proxy_count} ${d.proxy_count === 1 ? "proxy" : "proxies"}`);
            }
            parts.push(d.manufacturer || "Unknown Mfg");
            if (d.reason) parts.push(d.reason);
            return `
              <div class="pm-unknown-item">
                <div class="pm-unknown-item-main">
                  <div class="pm-unknown-room">${this._escUnknownBle(d.room)}</div>
                  <div class="pm-unknown-meta">${this._escUnknownBle(parts.join(" · "))}</div>
                </div>
                <span class="pm-unknown-id">${this._escUnknownBle(d.id)}</span>
              </div>
            `;
          })
          .join("");
        listHtml = `<div class="pm-unknown-list">${items}</div>`;
      } else if (unknownBle.rooms.length > 0) {
        const items = unknownBle.rooms
          .map(
            (r) => `
              <div class="pm-unknown-item">
                <div class="pm-unknown-item-main">
                  <div class="pm-unknown-room">${this._escUnknownBle(r.label)}</div>
                  <div class="pm-unknown-meta">${r.count} moving unknown BLE ${r.count === 1 ? "device" : "devices"}</div>
                </div>
              </div>
            `
          )
          .join("");
        listHtml = `<div class="pm-unknown-list">${items}</div>`;
      }
    }

    const baseBadge = !unknownBle.baselineComplete ? '<span class="pm-unknown-badge">Baselining…</span>' : "";
    const alertBadge = unknownBle.alertMode ? '<span class="pm-unknown-alert-pill">Alert Mode</span>' : "";

    return `
      <div class="${secCls}" id="pmUnknownBleSection">
        <button class="pm-unknown-toggle" data-pm-action="toggle-unknown-ble" aria-expanded="${collapsed ? "false" : "true"}">
          <span class="pm-unknown-toggle-left">
            <span>Unknown Moving BLE</span>
            <span class="pm-unknown-badge">${unknownBle.count}</span>
            ${alertBadge}
            ${baseBadge}
          </span>
          <span class="pm-unknown-chev">${collapsed ? "▸" : "▾"}</span>
        </button>
        ${listHtml}
      </div>
    `;
  }
  /* UNKNOWN_BLE_PRESENCE_HELPER_END */"""

UNKNOWN_BLE_PRESENCE_LISTENERS_JS = """    /* UNKNOWN_BLE_PRESENCE_LISTENERS_BEGIN */
    sr.getElementById("presenceQuickBar")?.addEventListener(
      "click",
      (e) => {
        const ubChip = e.target?.closest?.('[data-pres-open="unknown_ble"]');
        if (ubChip) {
          this._unknownBleCollapsed = false;
        }
      },
      true
    );

    sr.getElementById("stage")?.addEventListener("click", (e) => {
      const ubPill = e.target?.closest?.('.unknown-ble-pill, [data-pres-open="unknown_ble"]');
      if (!ubPill) return;
      e.stopPropagation();
      this._unknownBleCollapsed = false;
      this._openPresenceModal("unknown_ble");
    });

    sr.getElementById("presenceModal")?.addEventListener("click", (e) => {
      const ubBtn = e.target?.closest?.('[data-pm-action="toggle-unknown-ble"]');
      if (!ubBtn) return;
      e.stopPropagation();
      this._unknownBleCollapsed = !this._unknownBleCollapsed;
      this._renderPresenceModal();
    });
    /* UNKNOWN_BLE_PRESENCE_LISTENERS_END */"""

UNKNOWN_BLE_PRESENCE_SIG_JS = """    /* UNKNOWN_BLE_PRESENCE_SIG_BEGIN */
    if (isPresence && typeof this._collectUnknownBlePresence === "function") {
      const ub = this._collectUnknownBlePresence();
      sigParts.push(
        ub.count,
        ub.alertMode ? 1 : 0,
        ub.baselineComplete ? 1 : 0,
        ub.rooms.map((r) => `${r.key}:${r.count}`).join(","),
        ub.devices
          .map((d) => `${d.id}:${d.room}:${d.best_rssi ?? ""}:${d.proxy_count ?? ""}:${d.manufacturer}:${d.reason}`)
          .join(";")
      );
    }
    /* UNKNOWN_BLE_PRESENCE_SIG_END */"""

UNKNOWN_BLE_PRESENCE_QUICKBAR_JS = """        /* UNKNOWN_BLE_PRESENCE_QUICKBAR_BEGIN */
        if (typeof this._collectUnknownBlePresence === "function" && typeof this._renderUnknownBleQuickChip === "function") {
          const unknownBleQuick = this._collectUnknownBlePresence();
          const unknownChipHtml = this._renderUnknownBleQuickChip(unknownBleQuick);
          if (unknownChipHtml) {
            presQuickBar.innerHTML += unknownChipHtml;
          }
        }
        /* UNKNOWN_BLE_PRESENCE_QUICKBAR_END */"""

UNKNOWN_BLE_PRESENCE_PINS_JS = """          /* UNKNOWN_BLE_PRESENCE_PINS_BEGIN */
          if (
            typeof this._collectUnknownBlePresence === "function" &&
            typeof this._renderUnknownBleFloorPins === "function"
          ) {
            const unknownBleFloor = this._collectUnknownBlePresence();
            if (unknownBleFloor.count > 0) {
              const pinOffsets = {};
              const occupiedCoords = floorPresEntries.map((en) => {
                const key = `${en.x},${en.y}`;
                const idx = pinOffsets[key] || 0;
                pinOffsets[key] = idx + 1;
                const ox = idx === 0 ? 0 : idx % 2 === 1 ? 6 : -6;
                const oy = idx === 0 ? 0 : Math.floor((idx + 1) / 2) * 5;
                return { x: en.x + ox, y: en.y + oy };
              });
              const unknownPinsHtml = this._renderUnknownBleFloorPins(f.id, unknownBleFloor, occupiedCoords);
              if (unknownPinsHtml) {
                slot.innerHTML += unknownPinsHtml;
              }
            }
          }
          /* UNKNOWN_BLE_PRESENCE_PINS_END */"""

UNKNOWN_BLE_PRESENCE_MODAL_JS = """    /* UNKNOWN_BLE_PRESENCE_MODAL_BEGIN */
    if (typeof this._renderUnknownBleModalSection === "function") {
      const unknownModalHtml = this._renderUnknownBleModalSection();
      if (unknownModalHtml) {
        modal.innerHTML += unknownModalHtml;
      }
    }
    /* UNKNOWN_BLE_PRESENCE_MODAL_END */"""


def verify_patched_card_contents(card_js: str) -> None:
    """Assert all unknown-BLE Presence markers, entities, CSS rules, helpers, and handlers are present."""
    missing: list[str] = []

    for marker in REQUIRED_MARKERS:
        if marker not in card_js:
            missing.append(f"marker:{marker}")

    begin_idx = card_js.find(CSS_BEGIN_MARKER)
    end_idx = card_js.find(CSS_END_MARKER)
    style_close_idx = card_js.find("</style>")
    if begin_idx != -1 and end_idx != -1 and (style_close_idx == -1 or end_idx > style_close_idx):
        missing.append("placement:before_</style>")

    for token in (
        "binary_sensor.ble_unknown_moving_device",
        "sensor.ble_unknown_moving_count",
        "person.ryan_brock",
        "person.emily_brock",
        "_collectUnknownBlePresence",
        "_normalizeUnknownBleRoom",
        "_renderUnknownBleFloorPins",
        "_renderUnknownBleQuickChip",
        "_renderUnknownBleModalSection",
        ".unknown-ble-pill",
        ".unknown-ble-pill.alert-mode",
        ".shell.day-theme .unknown-ble-pill",
        ".pres-chip.unknown-ble-chip",
        ".pm-unknown-section",
        'data-pres-open="unknown_ble"',
        'data-pm-action="toggle-unknown-ble"',
        "Unknown Moving BLE",
        "@keyframes unknownBlePulse",
    ):
        if token not in card_js:
            missing.append(f"token:{token}")

    if missing:
        raise RuntimeError("Patched floorplan unknown-BLE presence verification failed; missing: " + ", ".join(missing))


def patch_card_js(card_js: str) -> str:
    """Idempotently patch brock-house-cycles-card.js with collapsed unknown-BLE room pills in the Presence lens."""
    out = _replace_or_insert_block(
        card_js,
        CSS_BEGIN_MARKER,
        CSS_END_MARKER,
        UNKNOWN_BLE_PRESENCE_CSS,
        (
            r"^\s*</style>",
            r"</style>",
        ),
        insert_before=True,
        label="UNKNOWN_BLE_PRESENCE_CSS",
    )

    out = _replace_or_insert_block(
        out,
        HELPER_BEGIN_MARKER,
        HELPER_END_MARKER,
        UNKNOWN_BLE_PRESENCE_HELPER_JS,
        r"^\s*_collectPresenceEntries\s*\(\s*\)\s*\{",
        insert_before=True,
        label="UNKNOWN_BLE_PRESENCE_HELPER",
    )

    out = _replace_or_insert_block(
        out,
        LISTENERS_BEGIN_MARKER,
        LISTENERS_END_MARKER,
        UNKNOWN_BLE_PRESENCE_LISTENERS_JS,
        (
            r'sr\.getElementById\("presenceModal"\)\?\.addEventListener\("click"[\s\S]*?\n\s*\}\);',
            r'sr\.getElementById\("presenceQuickBar"\)\?\.addEventListener\("click"[\s\S]*?\n\s*\}\);',
        ),
        insert_before=False,
        label="UNKNOWN_BLE_PRESENCE_LISTENERS",
    )

    out = _replace_or_insert_block(
        out,
        SIG_BEGIN_MARKER,
        SIG_END_MARKER,
        UNKNOWN_BLE_PRESENCE_SIG_JS,
        r'^\s*const\s+sig\s*=\s*sigParts\.join\("\|"\);',
        insert_before=True,
        label="UNKNOWN_BLE_PRESENCE_SIG",
    )

    out = _replace_or_insert_block(
        out,
        QUICKBAR_BEGIN_MARKER,
        QUICKBAR_END_MARKER,
        UNKNOWN_BLE_PRESENCE_QUICKBAR_JS,
        r"presQuickBar\.innerHTML\s*=\s*`[\s\S]*?`;",
        insert_before=False,
        label="UNKNOWN_BLE_PRESENCE_QUICKBAR",
    )

    out = _replace_or_insert_block(
        out,
        PINS_BEGIN_MARKER,
        PINS_END_MARKER,
        UNKNOWN_BLE_PRESENCE_PINS_JS,
        r'slot\.innerHTML\s*=\s*floorPresEntries[\s\S]*?\.join\(""\);',
        insert_before=False,
        label="UNKNOWN_BLE_PRESENCE_PINS",
    )

    out = _replace_or_insert_block(
        out,
        MODAL_BEGIN_MARKER,
        MODAL_END_MARKER,
        UNKNOWN_BLE_PRESENCE_MODAL_JS,
        (
            r'modal\.innerHTML\s*=\s*`[\s\S]*?<div class="pm-list">\$\{cardsHtml\}</div>\s*`;',
            r'(<div class="pm-list">\$\{cardsHtml\}</div>\s*`;)',
        ),
        insert_before=False,
        label="UNKNOWN_BLE_PRESENCE_MODAL",
    )

    verify_patched_card_contents(out)
    validate_js_syntax(out)
    return out


def verify_live_http(ha_url: str, ha_token: str = "") -> tuple[bool, list[str]]:
    """Verify HTTP 200 and unknown-BLE Presence overlay contents on the live JS card on Home Assistant."""
    errors: list[str] = []
    card_rel = "/local/brock-house-3d/brock-house-cycles-card.js"

    if ha_token:
        try:
            resources = asyncio.run(
                asyncio.wait_for(_ws_lovelace_resources(ha_url, ha_token, cache_buster=None), timeout=25)
            )
            matched = next((r for r in resources if card_rel in (r.get("url") or "")), None)
            if matched:
                card_rel = matched["url"]
                print(f"[verify] Lovelace resource URL: {card_rel}", flush=True)
            else:
                errors.append(f"Lovelace resource for {card_rel} not found via WebSocket")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Lovelace WebSocket query failed: {exc}")

    card_url = f"{ha_url}{card_rel}"
    status, body = _http_get(card_url)
    if status != 200:
        errors.append(f"HTTP {status} for live card: {card_url}")
    else:
        card_text = body.decode("utf-8", errors="replace")
        try:
            verify_patched_card_contents(card_text)
            print(f"OK [200] {card_url} ({len(body):,} bytes)", flush=True)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Live card content check failed ({card_url}): {exc}")

    return (len(errors) == 0), errors


def run_deploy(*, dry_run: bool = True, input_path: Path | None = None) -> int:
    """Execute fetch (or local read) -> patch -> syntax check -> optional Host 1 deploy -> WS bust -> HTTP verify."""
    if input_path is not None:
        source_js = input_path.read_text(encoding="utf-8")
        print(f"[1/4] Loaded local card JS ({len(source_js.encode('utf-8')):,} bytes) <- {input_path}", flush=True)
    else:
        source_js = fetch_live_card_and_backup(BACKUP_CARD_PATH)

    patched_js = patch_card_js(source_js)
    js_hash = hashlib.sha256(patched_js.encode("utf-8")).hexdigest()[:8]
    print(
        f"[2/4] Patched & syntax-checked card JS via node --check "
        f"(sha256={js_hash}, {len(patched_js.encode('utf-8')):,} bytes, Unknown-BLE Presence Overlay)",
        flush=True,
    )

    if dry_run:
        print("[dry-run] Skipping Host 1 upload, WebSocket cache-buster update, and HTTP check.", flush=True)
        return 0

    ha_url, ha_token = resolve_ha_credentials()
    deploy_card_to_host1(patched_js)
    cache_buster = f"{js_hash}{int(time.time()) & 0xFFFF:04x}"[:12]
    update_lovelace_resource_cache_buster(ha_url, ha_token, cache_buster=cache_buster)

    ok, errors = verify_live_http(ha_url, ha_token)
    if not ok:
        for err in errors:
            print(f"VERIFY ERROR: {err}", file=sys.stderr, flush=True)
        return 1

    print(
        "SUCCESS: Deployed and verified 3D floorplan unknown-BLE Presence overlay on live card (HTTP 200).",
        flush=True,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Patch and deploy 3D floorplan collapsed unknown-BLE room pills in the Presence lens."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch live card (or read --input), patch, and syntax-check via node --check without deploying.",
    )
    mode_group.add_argument(
        "--deploy",
        action="store_true",
        help="Deploy patched card to Host 1, bump Lovelace resource cache-buster, and verify HTTP 200.",
    )
    mode_group.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify HTTP 200 and unknown-BLE Presence overlay contents on the live HA card.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Optional local brock-house-cycles-card.js path to patch instead of fetching from Host 1.",
    )
    args = parser.parse_args(argv)

    if args.verify_only:
        ha_url, ha_token = resolve_ha_credentials()
        ok, errors = verify_live_http(ha_url, ha_token)
        if not ok:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr, flush=True)
            return 1
        print("VERIFIED: Live card returned HTTP 200 with unknown-BLE Presence overlay wired.", flush=True)
        return 0

    return run_deploy(dry_run=not args.deploy, input_path=args.input)


if __name__ == "__main__":
    raise SystemExit(main())
