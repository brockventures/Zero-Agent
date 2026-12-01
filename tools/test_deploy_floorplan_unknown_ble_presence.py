"""Unit tests for tools/deploy_floorplan_unknown_ble_presence.py."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import deploy_floorplan_unknown_ble_presence as mod

CARD_FIXTURE_UNPATCHED = """/* Brock House 4K Photorealistic Cycles Floorplan Card */
const BERMUDA_CONFIG = {
  activeProxies: "sensor.bermuda_global_active_proxy_count",
  totalProxies: "sensor.bermuda_global_total_proxy_count",
  visibleDevices: "sensor.bermuda_global_visible_device_count",
  areaCoords: {
    rosie_s_room: { floorId: "floor3", x: 75.5, y: 58.0, label: "Rosie's Room" },
    isaac_s_room: { floorId: "floor3", x: 63.0, y: 70.0, label: "Isaac's Room" },
    living_room: { floorId: "floor2", x: 32.0, y: 46.0, label: "Living Room" },
    primary_bedroom: { floorId: "floor2", x: 62.0, y: 69.0, label: "Primary Bedroom" },
    bedroom: { floorId: "floor2", x: 62.0, y: 69.0, label: "Primary Bedroom" },
    office: { floorId: "floor1", x: 24.0, y: 47.0, label: "Office" },
  },
  proxies: [],
  devices: [
    {
      id: "ryan",
      name: "Ryan",
      deviceName: "Pixel",
      personEntity: "person.ryan_brock",
      areaEntity: "sensor.ryan_room",
      accent: "#2dd4bf",
    },
  ],
};

const FLOORS = [
  { id: "floor3", label: "Floor 3", runningItems: [], lights: [], climateRooms: [], securityItems: [] },
  { id: "floor2", label: "Floor 2", runningItems: [], lights: [], climateRooms: [], securityItems: [] },
  { id: "floor1", label: "Floor 1", runningItems: [], lights: [], climateRooms: [], securityItems: [] },
];

class BrockHouseCyclesCard {
  constructor() {
    this._hass = null;
    this._rendered = true;
    this._activeFloor = "all";
    this._activeLens = "presence";
    this._activeRoom = null;
    this._activePresenceId = null;
    this._presenceModalOpen = false;
    this._pingFeedback = {};
    this._lastStateSig = "";
    this.shadowRoot = null;
  }

  _readNumericState(entityId) {
    const st = this._hass?.states?.[entityId];
    if (!st) return null;
    const n = Number(st.state);
    return Number.isFinite(n) ? n : null;
  }

  _normalizeAreaKey(raw) {
    if (!raw) return "";
    return String(raw)
      .toLowerCase()
      .replace(/['’]/g, "")
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "");
  }

  _resolveAreaCoord(areaIdOrName) {
    const key = this._normalizeAreaKey(areaIdOrName);
    if (!key) return null;
    if (BERMUDA_CONFIG.areaCoords[key]) return BERMUDA_CONFIG.areaCoords[key];
    for (const [k, v] of Object.entries(BERMUDA_CONFIG.areaCoords)) {
      if (key.includes(k) || k.includes(key)) return v;
    }
    return null;
  }

  _collectPresenceEntries() {
    const states = this._hass?.states || {};
    const entries = [];
    for (const dev of BERMUDA_CONFIG.devices) {
      const pSt = dev.personEntity ? states[dev.personEntity] : null;
      const aSt = dev.areaEntity ? states[dev.areaEntity] : null;
      const areaRaw = aSt && aSt.state && !["unknown", "unavailable", "none"].includes(aSt.state.toLowerCase()) ? aSt.state : "";
      const coord = this._resolveAreaCoord(areaRaw);
      const isHome = Boolean(coord) || pSt?.state === "home";
      entries.push({
        id: dev.id,
        name: dev.name,
        deviceName: dev.deviceName,
        avatar: "",
        initials: dev.name.slice(0, 1),
        accent: dev.accent,
        isHome,
        areaLabel: areaRaw || (coord ? coord.label : isHome ? "Home" : "Away"),
        floorId: coord ? coord.floorId : null,
        x: coord ? coord.x : null,
        y: coord ? coord.y : null,
        distanceFt: null,
        scanner: "",
        rssi: null,
        battery: null,
        notifyService: "",
        playSoundButton: "",
        trilatNodes: 0,
        infoEntity: dev.personEntity || "",
      });
    }
    return entries;
  }

  _openPresenceModal(presId = null) {
    this._activePresenceId = presId;
    this._presenceModalOpen = true;
    this._renderPresenceModal();
  }

  _closePresenceModal() {
    this._presenceModalOpen = false;
  }

  _renderPresenceModal() {
    const sr = this.shadowRoot;
    const backdrop = sr.getElementById("presenceBackdrop");
    const modal = sr.getElementById("presenceModal");
    if (!backdrop || !modal) return;
    if (!this._presenceModalOpen) {
      backdrop.classList.remove("open");
      return;
    }
    backdrop.classList.add("open");
    const entries = this._collectPresenceEntries();
    const cardsHtml = entries.map((en) => `<div class="pm-card">${en.name}</div>`).join("");
    modal.innerHTML = `
      <div class="pm-head">
        <div>
          <div class="pm-title">Bermuda Presence & Finder</div>
          <div class="pm-sub">Bermuda BLE Trilateration</div>
        </div>
        <button class="rd-close" data-pm-action="close" title="Close">×</button>
      </div>
      <div class="pm-list">${cardsHtml}</div>
    `;
  }

  _renderSkeleton() {
    return `
      <style>
        .presence-quick-bar { display: inline-flex; }
        .shell.day-theme .presence-quick-bar { color: #162638; }
      </style>
      <div class="shell">
        <div class="presence-bar-wrap" id="presenceBarWrap">
          <div class="presence-quick-bar" id="presenceQuickBar"></div>
        </div>
        <div class="stage" id="stage">
          ${FLOORS.map(
            (f) => `
            <div class="floor-card" data-floor-card="${f.id}">
              <div class="presence-layer" data-presence-layer="${f.id}">
                <div class="presence-pins-slot" data-presence-pins="${f.id}"></div>
              </div>
            </div>
          `
          ).join("")}
        </div>
        <div class="presence-backdrop" id="presenceBackdrop"><div class="presence-modal" id="presenceModal"></div></div>
      </div>
    `;
  }

  _bindListeners(sr) {
    sr.getElementById("presenceQuickBar")?.addEventListener("click", (e) => {
      const chip = e.target.closest("[data-pres-open]");
      if (!chip) return;
      e.stopPropagation();
      this._openPresenceModal(chip.dataset.presOpen || null);
    });

    sr.getElementById("stage")?.addEventListener("click", (e) => {
      const pin = e.target.closest(".pres-pin");
      if (!pin) return;
      e.stopPropagation();
      this._openPresenceModal(pin.dataset.presId || null);
    });

    sr.getElementById("presenceModal")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-pm-action]");
      if (!btn) return;
      e.stopPropagation();
      if (btn.dataset.pmAction === "close") this._closePresenceModal();
    });
  }

  _updateState(force = false) {
    if (!this._rendered) return;
    const sr = this.shadowRoot;
    const isPresence = this._activeLens === "presence";
    const sigParts = [
      this._activeFloor,
      this._activeLens,
      isPresence ? this._collectPresenceEntries().map((e) => `${e.id}:${e.areaLabel}`).join(",") : "",
    ];
    const sig = sigParts.join("|");
    if (!force && sig === this._lastStateSig) return;
    this._lastStateSig = sig;

    const presBarWrap = sr.getElementById("presenceBarWrap");
    const presQuickBar = sr.getElementById("presenceQuickBar");
    const presenceEntries = isPresence ? this._collectPresenceEntries() : [];
    if (presBarWrap && presQuickBar) {
      const showPresBar = isPresence && !this._activeRoom;
      presBarWrap.classList.toggle("visible", showPresBar);
      if (showPresBar) {
        const meshTxt = "5/5 Proxies";
        const chipsHtml = presenceEntries
          .map((en) => `<button class="pres-chip" data-pres-open="${en.id}">${en.name}</button>`)
          .join("");
        presQuickBar.innerHTML = `
          <span class="pres-stat"><span class="pres-stat-dot"></span>${meshTxt}</span>
          ${chipsHtml}
        `;
      }
    }

    for (const f of FLOORS) {
      const card = sr.querySelector(`.floor-card[data-floor-card="${f.id}"]`);
      const floorPresEntries = isPresence ? presenceEntries.filter((e) => e.floorId === f.id && e.x !== null && e.y !== null) : [];
      if (isPresence && card) {
        const slot = card.querySelector(`[data-presence-pins="${f.id}"]`);
        if (slot) {
          const offsets = {};
          slot.innerHTML = floorPresEntries
            .map((en) => {
              const key = `${en.x},${en.y}`;
              const idx = offsets[key] || 0;
              offsets[key] = idx + 1;
              const ox = idx === 0 ? 0 : (idx % 2 === 1 ? 6 : -6);
              const oy = idx === 0 ? 0 : Math.floor((idx + 1) / 2) * 5;
              return `<button class="pres-pin" data-pres-id="${en.id}" style="left:${en.x + ox}%;top:${en.y + oy}%;">${en.name}</button>`;
            })
            .join("");
        }
      }
    }

    if (this._presenceModalOpen) this._renderPresenceModal();
  }
}
"""


def test_patch_card_js_is_idempotent_and_contains_all_markers_and_css() -> None:
    patched_once = mod.patch_card_js(CARD_FIXTURE_UNPATCHED)
    patched_twice = mod.patch_card_js(patched_once)
    assert patched_once == patched_twice

    for marker in mod.REQUIRED_MARKERS:
        assert marker in patched_once
        assert patched_once.count(marker) == 1

    css_begin = patched_once.index(mod.CSS_BEGIN_MARKER)
    css_end = patched_once.index(mod.CSS_END_MARKER)
    style_end = patched_once.index("</style>")
    assert css_begin < css_end < style_end

    # Dark mode, day-theme light mode, and alert-mode animation CSS
    assert ".unknown-ble-pill {" in patched_once
    assert ".unknown-ble-pill.alert-mode {" in patched_once
    assert ".shell.day-theme .unknown-ble-pill {" in patched_once
    assert ".shell.day-theme .unknown-ble-pill.alert-mode {" in patched_once
    assert ".pres-chip.unknown-ble-chip" in patched_once
    assert ".shell.day-theme .pres-chip.unknown-ble-chip" in patched_once
    assert ".pm-unknown-section" in patched_once
    assert ".shell.day-theme .pm-unknown-section" in patched_once
    assert "@keyframes unknownBlePulse" in patched_once


def test_patch_card_js_on_live_card_backup_passes_node_check() -> None:
    candidates = [
        Path("/workspace/scratch/brock-house-cycles-card.oven-meater.backup.js"),
        Path("/workspace/scratch/brock-house-cycles-card.room-music.backup.js"),
        Path("/workspace/scratch/brock-house-cycles-card.readability-touch.backup.js"),
    ]
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        pytest.skip("No cached brock-house-cycles-card backup found in /workspace/scratch")

    raw_js = target.read_text(encoding="utf-8")
    patched_once = mod.patch_card_js(raw_js)
    patched_twice = mod.patch_card_js(patched_once)
    assert patched_once == patched_twice
    mod.verify_patched_card_contents(patched_once)
    mod.validate_js_syntax(patched_once)


def test_verify_patched_card_contents_rejects_unpatched() -> None:
    patched = mod.patch_card_js(CARD_FIXTURE_UNPATCHED)
    mod.verify_patched_card_contents(patched)
    with pytest.raises(RuntimeError, match="Patched floorplan unknown-BLE presence verification failed"):
        mod.verify_patched_card_contents(CARD_FIXTURE_UNPATCHED)


def test_unknown_ble_presence_behavioral_node() -> None:
    patched = mod.patch_card_js(CARD_FIXTURE_UNPATCHED)
    harness = (
        patched
        + """
// Override Date.prototype.getHours deterministically for controlled day vs overnight tests
let mockHour = 14;
Date.prototype.getHours = function () {
  return mockHour;
};

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    toggle: (c, force) => {
      const shouldAdd = force === undefined ? !set.has(c) : Boolean(force);
      if (shouldAdd) set.add(c);
      else set.delete(c);
      return shouldAdd;
    },
    contains: (c) => set.has(c),
  };
}

function makeMockEl(id = "") {
  const listeners = {};
  return {
    id,
    innerHTML: "",
    classList: makeClassList(),
    listeners,
    addEventListener: (evt, fn, opts) => {
      const capture = Boolean(opts === true || opts?.capture);
      const key = `${evt}:${capture ? "cap" : "bub"}`;
      if (!listeners[key]) listeners[key] = [];
      listeners[key].push(fn);
    },
    dispatchClick: (target) => {
      const evt = { target, stopPropagation: () => {} };
      for (const fn of listeners["click:cap"] || []) fn(evt);
      for (const fn of listeners["click:bub"] || []) fn(evt);
    },
  };
}

const slots = {
  floor3: { innerHTML: "" },
  floor2: { innerHTML: "" },
  floor1: { innerHTML: "" },
};
const floorCards = {
  floor3: { querySelector: (sel) => (sel.includes("floor3") ? slots.floor3 : null) },
  floor2: { querySelector: (sel) => (sel.includes("floor2") ? slots.floor2 : null) },
  floor1: { querySelector: (sel) => (sel.includes("floor1") ? slots.floor1 : null) },
};
const presBarWrap = makeMockEl("presenceBarWrap");
const presQuickBar = makeMockEl("presenceQuickBar");
const stageEl = makeMockEl("stage");
const presenceBackdrop = makeMockEl("presenceBackdrop");
const presenceModal = makeMockEl("presenceModal");

const shadowRoot = {
  getElementById: (id) => {
    if (id === "presenceBarWrap") return presBarWrap;
    if (id === "presenceQuickBar") return presQuickBar;
    if (id === "stage") return stageEl;
    if (id === "presenceBackdrop") return presenceBackdrop;
    if (id === "presenceModal") return presenceModal;
    return null;
  },
  querySelector: (sel) => {
    const m = sel.match(/\\[data-floor-card="([^"]+)"\\]/);
    return m ? floorCards[m[1]] || null : null;
  },
};

const card = new BrockHouseCyclesCard();
card.shadowRoot = shadowRoot;
card._bindListeners(shadowRoot);

// 1. Room normalization checks against BERMUDA_CONFIG.areaCoords
const normRooms = {
  living: card._normalizeUnknownBleRoom("Living Room"),
  office: card._normalizeUnknownBleRoom("Office"),
  rosie: card._normalizeUnknownBleRoom("Rosie's Room"),
  isaac: card._normalizeUnknownBleRoom("Isaac's Room"),
  bedroom: card._normalizeUnknownBleRoom("Bedroom"),
};

// 2. Zero-count quiet behavior
card._hass = {
  states: {
    "person.ryan_brock": { state: "home", attributes: {} },
    "person.emily_brock": { state: "home", attributes: {} },
    "sensor.ryan_room": { state: "Living Room", attributes: {} },
    "binary_sensor.ble_unknown_moving_device": {
      state: "off",
      attributes: {
        moving_unknown_count: 0,
        rooms_occupied: {},
        devices: [],
        baseline_complete: true,
      },
    },
    "sensor.ble_unknown_moving_count": {
      state: "0",
      attributes: {
        moving_unknown_count: 0,
        rooms_occupied: {},
        devices: [],
        baseline_complete: true,
      },
    },
  },
};
card._updateState(true);
card._presenceModalOpen = true;
card._renderPresenceModal();

const zeroState = {
  collected: card._collectUnknownBlePresence(),
  floor1Slot: slots.floor1.innerHTML,
  floor2Slot: slots.floor2.innerHTML,
  floor3Slot: slots.floor3.innerHTML,
  quickBarHtml: presQuickBar.innerHTML,
  modalHtml: presenceModal.innerHTML,
};

// 3. Multi-device single-pill-per-room aggregation & collision offset (normal daytime)
card._presenceModalOpen = false;
card._hass = {
  states: {
    "person.ryan_brock": { state: "home", attributes: {} },
    "person.emily_brock": { state: "not_home", attributes: {} },
    "sensor.ryan_room": { state: "Living Room", attributes: {} },
    "binary_sensor.ble_unknown_moving_device": {
      state: "on",
      attributes: {
        moving_unknown_count: 5,
        rooms_occupied: { "Living Room": 2, Office: 3 },
        devices: [
          { id: "**:**:**:11:22:33", room: "Living Room", best_rssi: -61, proxy_count: 3, reason: "rssi_swing", manufacturer: "Apple" },
          { id: "**:**:**:44:55:66", room: "Living Room", best_rssi: -68, proxy_count: 2, reason: "room_transition", manufacturer: "Samsung" },
          { id: "**:**:**:77:88:99", room: "Office", best_rssi: -58, proxy_count: 2, reason: "rssi_swing", manufacturer: "Tile" },
          { id: "**:**:**:AA:BB:CC", room: "Office", best_rssi: -64, proxy_count: 2, reason: "new_moving", manufacturer: "" },
          { id: "**:**:**:DD:EE:FF", room: "Office", best_rssi: -70, proxy_count: 2, reason: "rssi_swing", manufacturer: "Google" },
        ],
        baseline_complete: true,
      },
    },
    "sensor.ble_unknown_moving_count": {
      state: "5",
      attributes: {
        moving_unknown_count: 5,
        rooms_occupied: { "Living Room": 2, Office: 3 },
        devices: [
          { id: "**:**:**:11:22:33", room: "Living Room", best_rssi: -61, proxy_count: 3, reason: "rssi_swing", manufacturer: "Apple" },
          { id: "**:**:**:44:55:66", room: "Living Room", best_rssi: -68, proxy_count: 2, reason: "room_transition", manufacturer: "Samsung" },
          { id: "**:**:**:77:88:99", room: "Office", best_rssi: -58, proxy_count: 2, reason: "rssi_swing", manufacturer: "Tile" },
          { id: "**:**:**:AA:BB:CC", room: "Office", best_rssi: -64, proxy_count: 2, reason: "new_moving", manufacturer: "" },
          { id: "**:**:**:DD:EE:FF", room: "Office", best_rssi: -70, proxy_count: 2, reason: "rssi_swing", manufacturer: "Google" },
        ],
        baseline_complete: true,
      },
    },
  },
};
card._updateState(true);

const activeMultiRoom = {
  collected: card._collectUnknownBlePresence(),
  floor1Slot: slots.floor1.innerHTML,
  floor2Slot: slots.floor2.innerHTML,
  floor3Slot: slots.floor3.innerHTML,
  quickBarHtml: presQuickBar.innerHTML,
};

// 4. Single-room quickbar label check
card._hass.states["sensor.ble_unknown_moving_count"] = {
  state: "1",
  attributes: {
    moving_unknown_count: 1,
    rooms_occupied: { "Living Room": 1 },
    devices: [
      { id: "**:**:**:11:22:33", room: "Living Room", best_rssi: -61, proxy_count: 3, reason: "rssi_swing", manufacturer: "Apple" },
    ],
    baseline_complete: false,
  },
};
card._hass.states["binary_sensor.ble_unknown_moving_device"].attributes = card._hass.states["sensor.ble_unknown_moving_count"].attributes;
card._updateState(true);
const singleRoomQuickBar = presQuickBar.innerHTML;

// 5. Alert mode when both Ryan and Emily are not_home (daytime hour 14)
card._hass.states["person.ryan_brock"].state = "not_home";
card._hass.states["person.emily_brock"].state = "not_home";
card._hass.states["sensor.ble_unknown_moving_count"] = {
  state: "2",
  attributes: {
    moving_unknown_count: 2,
    rooms_occupied: { "Rosie's Room": 2 },
    devices: [
      { id: "**:**:**:12:34:56", room: "Rosie's Room", best_rssi: -62, proxy_count: 2, reason: "rssi_swing", manufacturer: "Apple" },
      { id: "**:**:**:65:43:21", room: "Rosie's Room", best_rssi: -66, proxy_count: 2, reason: "room_transition", manufacturer: "Tile" },
    ],
    baseline_complete: true,
  },
};
card._hass.states["binary_sensor.ble_unknown_moving_device"].attributes = card._hass.states["sensor.ble_unknown_moving_count"].attributes;
card._updateState(true);

const bothAwayAlert = {
  collected: card._collectUnknownBlePresence(),
  floor3Slot: slots.floor3.innerHTML,
  quickBarHtml: presQuickBar.innerHTML,
};

// 6. Alert mode overnight (hour 23 and hour 3) even when both are home
card._hass.states["person.ryan_brock"].state = "home";
card._hass.states["person.emily_brock"].state = "home";
mockHour = 23;
const night23Alert = card._collectUnknownBlePresence().alertMode;
mockHour = 3;
const night3Alert = card._collectUnknownBlePresence().alertMode;
mockHour = 6;
const morning6Alert = card._collectUnknownBlePresence().alertMode;
mockHour = 14;

// 7. Tap-to-inspect unknown_ble pill -> opens modal with expanded Unknown Moving BLE section, then toggle collapse
mockHour = 23; // verify alert-mode badge inside modal too
stageEl.dispatchClick({
  closest: (sel) => (sel.includes("unknown-ble-pill") ? { dataset: { presOpen: "unknown_ble" } } : null),
});
const modalExpandedHtml = presenceModal.innerHTML;
const modalOpenAfterTap = card._presenceModalOpen;
const activePresAfterTap = card._activePresenceId;
mockHour = 14;

// Toggle collapse via modal header click
presenceModal.dispatchClick({
  closest: (sel) => (sel.includes("toggle-unknown-ble") ? { dataset: { pmAction: "toggle-unknown-ble" } } : null),
});
const modalCollapsedHtml = presenceModal.innerHTML;

// Re-tap quickbar chip -> auto-expands again
presQuickBar.dispatchClick({
  closest: (sel) => (sel.includes("data-pres-open") ? { dataset: { presOpen: "unknown_ble" } } : null),
});
const modalReexpandedHtml = presenceModal.innerHTML;

console.log(JSON.stringify({
  normRooms,
  zeroState,
  activeMultiRoom,
  singleRoomQuickBar,
  bothAwayAlert,
  night23Alert,
  night3Alert,
  morning6Alert,
  modalOpenAfterTap,
  activePresAfterTap,
  modalExpandedHtml,
  modalCollapsedHtml,
  modalReexpandedHtml,
}));
"""
    )

    with tempfile.NamedTemporaryFile(mode="w", suffix=".js", encoding="utf-8", delete=False) as tmp:
        tmp.write(harness)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            ["node", str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        res = json.loads(proc.stdout.strip())
    finally:
        tmp_path.unlink(missing_ok=True)

    # Room normalization assertions
    nr = res["normRooms"]
    assert nr["living"]["floorId"] == "floor2" and nr["living"]["x"] == 32.0
    assert nr["office"]["floorId"] == "floor1" and nr["office"]["x"] == 24.0
    assert nr["rosie"]["floorId"] == "floor3" and nr["rosie"]["x"] == 75.5
    assert nr["isaac"]["floorId"] == "floor3" and nr["isaac"]["x"] == 63.0
    assert nr["bedroom"]["floorId"] == "floor2" and nr["bedroom"]["x"] == 62.0

    # Zero-count quiet behavior assertions
    zs = res["zeroState"]
    assert zs["collected"]["count"] == 0
    assert zs["collected"]["rooms"] == []
    assert zs["collected"]["devices"] == []
    assert zs["collected"]["alertMode"] is False
    assert "unknown-ble-pill" not in zs["floor1Slot"]
    assert "unknown-ble-pill" not in zs["floor2Slot"]
    assert "unknown-ble-pill" not in zs["floor3Slot"]
    assert "unknown-ble-chip" not in zs["quickBarHtml"]
    assert "Unknown Moving BLE" not in zs["modalHtml"]

    # 1-pill-per-room aggregation & collision avoidance
    am = res["activeMultiRoom"]
    assert am["collected"]["count"] == 5
    assert am["collected"]["alertMode"] is False
    assert len(am["collected"]["rooms"]) == 2
    assert len(re.findall(r'class="unknown-ble-pill"', am["floor2Slot"])) == 1
    assert "+2?" in am["floor2Slot"]
    assert 'data-pres-open="unknown_ble"' in am["floor2Slot"]
    assert len(re.findall(r'class="unknown-ble-pill"', am["floor1Slot"])) == 1
    assert "+3?" in am["floor1Slot"]
    assert "unknown-ble-pill" not in am["floor3Slot"]
    # Household pin for Ryan is at Living Room center (32%, 46%); unknown pill must be offset away from (32, 46)
    assert "left:32%;top:46%;" in am["floor2Slot"]
    m_pos = re.search(r'class="unknown-ble-pill"[^>]*style="left:([0-9.]+)%;top:([0-9.]+)%;"', am["floor2Slot"])
    assert m_pos is not None
    pill_x, pill_y = float(m_pos.group(1)), float(m_pos.group(2))
    assert (pill_x, pill_y) != (32.0, 46.0)
    assert ((pill_x - 32.0) ** 2 + (pill_y - 46.0) ** 2) ** 0.5 >= 5.0
    assert "5 Unknown · 2 Rooms" in am["quickBarHtml"]

    # Single-room quickbar label
    assert "1 Unknown · Living Room" in res["singleRoomQuickBar"]

    # Alert mode elevation (both away + overnight)
    ba = res["bothAwayAlert"]
    assert ba["collected"]["alertMode"] is True
    assert 'class="unknown-ble-pill alert-mode"' in ba["floor3Slot"]
    assert "+2?" in ba["floor3Slot"]
    assert "unknown-ble-chip alert-mode" in ba["quickBarHtml"]
    assert "⚠️ 2 Unknown" in ba["quickBarHtml"]
    assert res["night23Alert"] is True
    assert res["night3Alert"] is True
    assert res["morning6Alert"] is False

    # Modal tap-to-inspect & collapsible section
    assert res["modalOpenAfterTap"] is True
    assert res["activePresAfterTap"] == "unknown_ble"
    exp = res["modalExpandedHtml"]
    assert "Unknown Moving BLE" in exp
    assert "Rosie&#39;s Room" in exp
    assert "-62 dBm" in exp
    assert "2 proxies" in exp
    assert "Apple" in exp
    assert "rssi_swing" in exp
    assert "**:**:**:12:34:56" in exp
    assert "Alert Mode" in exp

    col = res["modalCollapsedHtml"]
    assert "Unknown Moving BLE" in col
    assert "pm-unknown-list" not in col

    reexp = res["modalReexpandedHtml"]
    assert "pm-unknown-list" in reexp


def test_cli_dry_run_deploy_and_verify_only(tmp_path: Path) -> None:
    local_card = tmp_path / "card.js"
    local_card.write_text(CARD_FIXTURE_UNPATCHED, encoding="utf-8")

    # --dry-run with --input
    rc_input_dry = mod.main(["--dry-run", "--input", str(local_card)])
    assert rc_input_dry == 0

    # --dry-run fetching live card (mocked)
    with (
        mock.patch.object(mod, "fetch_live_card_and_backup", return_value=CARD_FIXTURE_UNPATCHED) as mock_fetch,
        mock.patch.object(mod, "deploy_card_to_host1") as mock_deploy,
    ):
        rc_dry = mod.main(["--dry-run"])
    assert rc_dry == 0
    mock_fetch.assert_called_once_with(mod.BACKUP_CARD_PATH)
    mock_deploy.assert_not_called()

    # --deploy
    patched = mod.patch_card_js(CARD_FIXTURE_UNPATCHED)

    async def fake_ws(*_args: object, **_kwargs: object) -> list[dict[str, str]]:
        return [{"id": "1", "url": "/local/brock-house-3d/brock-house-cycles-card.js?v=abcdef12"}]

    with (
        mock.patch.object(mod, "resolve_ha_credentials", return_value=("http://198.51.100.10:8123", "tok")),
        mock.patch.object(mod, "fetch_live_card_and_backup", return_value=CARD_FIXTURE_UNPATCHED),
        mock.patch.object(mod, "deploy_card_to_host1") as mock_deploy_live,
        mock.patch.object(mod, "update_lovelace_resource_cache_buster") as mock_bust,
        mock.patch.object(mod, "_ws_lovelace_resources", side_effect=fake_ws),
        mock.patch.object(mod, "_http_get", return_value=(200, patched.encode("utf-8"))),
    ):
        rc_deploy = mod.main(["--deploy"])
    assert rc_deploy == 0
    mock_deploy_live.assert_called_once_with(patched)
    mock_bust.assert_called_once()

    # --verify-only
    with (
        mock.patch.object(mod, "resolve_ha_credentials", return_value=("http://198.51.100.10:8123", "tok")),
        mock.patch.object(mod, "_ws_lovelace_resources", side_effect=fake_ws),
        mock.patch.object(mod, "_http_get", return_value=(200, patched.encode("utf-8"))),
    ):
        rc_verify = mod.main(["--verify-only"])
    assert rc_verify == 0
