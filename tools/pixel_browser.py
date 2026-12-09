#!/usr/bin/env python3
# ruff: noqa: BLE001, EXE001, I001, PLW1510, RUF059, RUF100, S110, SIM117, UP006, UP035, UP045
"""Pixel 8 Pro Real-Device Browser Automation CLI (over ADB CDP).

Enables headless browser automation on a physical Pixel 8 Pro (husky)
using Chrome DevTools Protocol (CDP) forwarded over ADB.

Serves as an emergency fallback when headless server browsers (Playwright/Puppeteer)
encounter aggressive anti-bot protections (Cloudflare Turnstile, DataDome, Akamai)
or CAPTCHAs that require genuine mobile hardware signatures (Tensor G3, genuine GPU,
real touch event dispatch, residential/mobile networking).

Safety Guard:
Checks for active OctoPrint 3D print jobs and IP Webcam streaming to prevent
disrupting print bed monitoring.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import contextvars
import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

log = logging.getLogger("pixel_browser")

for _p in ("/workspace", "/workspace/tools"):
    if _p not in sys.path:
        sys.path.insert(0, _p)

ADB_BIN = "/workspace/tools/bin/adb"
if not os.path.exists(ADB_BIN):
    ADB_BIN = "/workspace/scratch/platform-tools/platform-tools/adb"

try:
    from tools import dsm_update_monitor
except ImportError:
    import dsm_update_monitor  # type: ignore

import nas_config
HOST2_IP = nas_config.HOST_2_IP
ADB_PORT = "5037"
USB_SERIAL = "36261FDJG0003L"
CHROME_PACKAGES = ("com.android.chrome", "com.chrome.beta")
CDP_PROBE_TIMEOUT_SEC = 3.0
PIXEL_SESSION_LOCK_PATH = Path("/tmp/pixel_browser_session.lock")
PIXEL_SESSION_LOCK_TIMEOUT_SEC = 180.0
PIXEL_SESSION_LOCK_POLL_INTERVAL_SEC = 0.25

_HOST2_HEAL_ATTEMPTED: contextvars.ContextVar[Optional[List[bool]]] = contextvars.ContextVar(
    "_HOST2_HEAL_ATTEMPTED", default=None
)


def _resolve_wifi_device() -> str:
    val = os.environ.get("PIXEL_WIFI_ADB", "").strip()
    if val:
        return val
    env_file = Path("/secrets/env.json")
    if env_file.exists():
        try:
            data = json.loads(env_file.read_text(encoding="utf-8"))
            return str(data.get("PIXEL_WIFI_ADB", "")).strip()
        except Exception:
            pass
    return ""


WIFI_DEVICE = _resolve_wifi_device()
CDP_PORT = 9223
IP_WEBCAM_URL = f"http://{HOST2_IP}:3333/status.json"


def _check_host2_adb_device() -> Tuple[bool, str]:
    """Return (True, 'ok') if Host 2 ADB (:5037) is reachable and lists USB_SERIAL online."""
    try:
        res = subprocess.run(
            [ADB_BIN, "-H", HOST2_IP, "-P", ADB_PORT, "devices"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        stdout = res.stdout or ""
        stderr = res.stderr or ""
        if res.returncode == 0 and f"{USB_SERIAL}\tdevice" in stdout:
            return True, "ok"
        detail = (stderr or stdout).strip() or f"returncode={res.returncode}"
        return False, detail
    except Exception as exc:
        return False, str(exc)


def _recover_host2_adb() -> Dict[str, Any]:
    """Invoke dsm_update_monitor.ensure_host2_adb() to restore USB permissions, Host 2 ADB :5037, and tcp:9223."""
    try:
        res = dsm_update_monitor.ensure_host2_adb()
        log.info(
            "Host 2 ADB recovery finished: ok=%s device_online=%s forward_active=%s",
            res.get("ok"),
            res.get("device_online"),
            res.get("forward_active"),
        )
        return res
    except Exception as exc:
        log.warning("Host 2 ADB recovery via ensure_host2_adb() failed: %s", exc)
        return {"ok": False, "device_online": False, "forward_active": False, "error": str(exc)}


def get_adb_command_prefix(auto_heal: bool = True) -> Tuple[List[str], str]:
    """Resolve ADB command prefix, strictly targeting the Pixel 8 Pro (husky) via Host 2 USB, local USB, or configured PIXEL_WIFI_ADB."""
    # 1. Try USB via Host 2 ADB server first (explicitly pinned to USB_SERIAL)
    host2_ok, host2_reason = _check_host2_adb_device()
    if host2_ok:
        return [ADB_BIN, "-H", HOST2_IP, "-P", ADB_PORT, "-s", USB_SERIAL], "usb"

    # 2. Check local connected devices ONLY if they match USB_SERIAL or WIFI_DEVICE (never hijack unrelated ADB devices like ApoloSign)
    try:
        res = subprocess.run([ADB_BIN, "devices"], capture_output=True, text=True, timeout=2)
        for line in (res.stdout or "").splitlines():
            if "\tdevice" in line and not line.startswith("List"):
                dev = line.split("\t")[0].strip()
                if dev and (dev == USB_SERIAL or (WIFI_DEVICE and dev == WIFI_DEVICE)):
                    return [ADB_BIN, "-s", dev], "local"
    except Exception:
        pass

    # 3. Self-heal Host 2 ADB (:5037) via ensure_host2_adb() when connection is refused or USB_SERIAL is missing
    heal_state = _HOST2_HEAL_ATTEMPTED.get()
    if auto_heal and (heal_state is None or not heal_state[0]):
        log.warning(
            "Host 2 ADB (:5037) unavailable or %s missing (%s); invoking ensure_host2_adb()",
            USB_SERIAL,
            host2_reason,
        )
        if heal_state is not None:
            heal_state[0] = True
        _recover_host2_adb()
        host2_ok_after, _ = _check_host2_adb_device()
        if host2_ok_after:
            return [ADB_BIN, "-H", HOST2_IP, "-P", ADB_PORT, "-s", USB_SERIAL], "usb"

    # 4. Try connecting to Wi-Fi device locally if configured
    if WIFI_DEVICE:
        try:
            subprocess.run([ADB_BIN, "connect", WIFI_DEVICE], capture_output=True, text=True, timeout=3)
            res = subprocess.run([ADB_BIN, "devices"], capture_output=True, text=True, timeout=2)
            if f"{WIFI_DEVICE}\tdevice" in (res.stdout or ""):
                return [ADB_BIN, "-s", WIFI_DEVICE], "local"
        except Exception:
            pass
        return [ADB_BIN, "-s", WIFI_DEVICE], "local"

    # Fallback to Host 2 USB ADB server
    return [ADB_BIN, "-H", HOST2_IP, "-P", ADB_PORT, "-s", USB_SERIAL], "usb"


def run_adb_shell(cmd_args: List[str], timeout: int = 10) -> subprocess.CompletedProcess:
    prefix, _ = get_adb_command_prefix()
    full_cmd = prefix + ["shell"] + cmd_args
    return subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)


def check_printer_conflict() -> Tuple[bool, str]:
    """Check if the phone is currently actively serving an OctoPrint 3D print."""
    try:
        req = urllib.request.Request(IP_WEBCAM_URL)
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if resp.status == 200:
                return True, "IP Webcam is currently active on port 3333 (possible 3D print in progress)"
    except Exception:
        pass
    return False, "Clear (IP Webcam offline)"


def get_device_status() -> Dict[str, Any]:
    """Retrieve hardware and battery telemetry from the Pixel 8 Pro."""
    prefix, transport = get_adb_command_prefix()
    conflict, conflict_msg = check_printer_conflict()

    status_data = {
        "device": "Pixel 8 Pro (husky)",
        "transport": transport,
        "serial": USB_SERIAL,
        "conflict": conflict,
        "conflict_message": conflict_msg,
        "battery_pct": None,
        "temperature_c": None,
        "charging": False,
        "screen_awake": False,
    }

    try:
        res_bat = run_adb_shell(["dumpsys", "battery"])
        if res_bat.returncode == 0:
            for line in res_bat.stdout.splitlines():
                line = line.strip()
                if line.startswith("level:"):
                    status_data["battery_pct"] = int(line.split(":")[1].strip())
                elif line.startswith("temperature:"):
                    status_data["temperature_c"] = float(line.split(":")[1].strip()) / 10.0
                elif line.startswith("status:"):
                    status_data["charging"] = line.split(":")[1].strip() == "2"

        res_pwr = run_adb_shell(["dumpsys", "power"])
        if res_pwr.returncode == 0:
            for line in res_pwr.stdout.splitlines():
                if "mWakefulness=" in line:
                    status_data["screen_awake"] = "Awake" in line
                    break
    except Exception as e:
        status_data["error"] = str(e)

    return status_data


ADB_KEYEVENT_TIMEOUT_SEC = 8


def _run_adb_keyevent(
    prefix: List[str],
    keycode: str,
    timeout: int = ADB_KEYEVENT_TIMEOUT_SEC,
    retries: int = 1,
) -> bool:
    """Send an Android ADB keyevent, retrying on transient TimeoutExpired without crashing the session."""
    cmd = prefix + ["shell", "input", "keyevent", str(keycode)]
    attempts = 1 + max(0, retries)
    for attempt in range(1, attempts + 1):
        try:
            subprocess.run(cmd, capture_output=True, timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            log.warning(
                "ADB keyevent %s timed out after %ss (attempt %d/%d)",
                keycode,
                timeout,
                attempt,
                attempts,
            )
            if attempt < attempts:
                time.sleep(0.25)
    return False


def wake_and_unlock() -> bool:
    """Wake screen and unlock keyguard without failing the session on transient ADB wake timeouts."""
    prefix, _ = get_adb_command_prefix()
    # 224 = KEYCODE_WAKEUP, 82 = KEYCODE_MENU (unlocks standard swipe lock)
    woke = _run_adb_keyevent(prefix, "224")
    unlocked = _run_adb_keyevent(prefix, "82")
    time.sleep(0.5)
    return woke and unlocked


def sleep_screen() -> bool:
    """Put display to sleep unconditionally (KEYCODE_SLEEP = 223) without crashing on transient ADB timeout."""
    prefix, _ = get_adb_command_prefix()
    return _run_adb_keyevent(prefix, "223")


def setup_cdp_forwarding(remove_existing: bool = False) -> bool:
    """Ensure ADB port forwarding for Chrome DevTools Protocol."""
    prefix, _ = get_adb_command_prefix()
    if remove_existing:
        rm_cmd = prefix + ["forward", "--remove", f"tcp:{CDP_PORT}"]
        try:
            subprocess.run(rm_cmd, capture_output=True, text=True, timeout=5)
        except Exception as exc:
            log.debug("Ignoring forward --remove error for tcp:%s: %s", CDP_PORT, exc)
    fwd_cmd = prefix + ["forward", f"tcp:{CDP_PORT}", "localabstract:chrome_devtools_remote"]
    try:
        res = subprocess.run(fwd_cmd, capture_output=True, text=True, timeout=5)
        return res.returncode == 0
    except Exception as exc:
        log.warning("ADB forward tcp:%s failed: %s", CDP_PORT, exc)
        return False


def force_stop_browsers(prefix: Optional[List[str]] = None) -> None:
    """Force-stop both Chrome and Chrome Beta to clear wedged @chrome_devtools_remote sockets."""
    if prefix is None:
        prefix, _ = get_adb_command_prefix()
    for pkg in CHROME_PACKAGES:
        try:
            subprocess.run(
                prefix + ["shell", "am", "force-stop", pkg],
                capture_output=True,
                timeout=5,
            )
        except Exception as exc:
            log.warning("Failed to force-stop %s: %s", pkg, exc)


def probe_cdp_version(
    cdp_host: str,
    port: int = CDP_PORT,
    timeout: float = CDP_PROBE_TIMEOUT_SEC,
) -> bool:
    """Probe http://<cdp_host>:<port>/json/version to confirm Chrome CDP is responsive."""
    url = f"http://{cdp_host}:{port}/json/version"
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            raw = resp.read()
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            data = json.loads(raw)
            return isinstance(data, dict) and (
                "webSocketDebuggerUrl" in data or "Browser" in data
            )
    except Exception as exc:
        log.warning("CDP health probe %s failed: %s", url, exc)
        return False


def launch_chrome():
    """Ensure mobile Chrome is launched and in foreground without creating new tabs (stopping Chrome Beta first so @chrome_devtools_remote never collides)."""
    prefix, _ = get_adb_command_prefix()
    try:
        subprocess.run(
            prefix + ["shell", "am", "force-stop", "com.chrome.beta"],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass
    am_cmd = ["am", "start", "-n", "com.android.chrome/com.google.android.apps.chrome.Main"]
    subprocess.run(prefix + ["shell"] + am_cmd, capture_output=True, timeout=5)
    time.sleep(1.0)


def launch_chrome_beta():
    """Ensure mobile Chrome Beta is launched and in foreground (stopping stock Chrome first so @chrome_devtools_remote is owned by Beta)."""
    prefix, _ = get_adb_command_prefix()
    try:
        subprocess.run(
            prefix + ["shell", "am", "force-stop", "com.android.chrome"],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass
    am_cmd = ["am", "start", "-n", "com.chrome.beta/com.google.android.apps.chrome.Main"]
    subprocess.run(prefix + ["shell"] + am_cmd, capture_output=True, timeout=5)
    time.sleep(1.5)


def _launch_requested_browser(browser: str) -> None:
    """Launch the requested mobile browser ('chrome' or 'chrome_beta')."""
    if browser == "chrome_beta":
        launch_chrome_beta()
    else:
        launch_chrome()


@contextmanager
def _acquire_pixel_session_lock(
    lock_path: Optional[Path] = None,
    timeout: Optional[float] = None,
    poll_interval: Optional[float] = None,
):
    """Acquire an exclusive cross-process flock mutex with a bounded wait timeout."""
    target_path = PIXEL_SESSION_LOCK_PATH if lock_path is None else Path(lock_path)
    wait_timeout = PIXEL_SESSION_LOCK_TIMEOUT_SEC if timeout is None else float(timeout)
    interval = (
        PIXEL_SESSION_LOCK_POLL_INTERVAL_SEC if poll_interval is None else float(poll_interval)
    )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, wait_timeout)
        waited = False
        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if not isinstance(exc, BlockingIOError) and exc.errno not in (
                    errno.EAGAIN,
                    errno.EWOULDBLOCK,
                ):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"Timed out after {wait_timeout:.1f}s waiting for Pixel 8 Pro session lock ({target_path})."
                    ) from exc
                if not waited:
                    log.info(
                        "Waiting for active Pixel 8 Pro session lock (%s, timeout=%.1fs)...",
                        target_path,
                        wait_timeout,
                    )
                    waited = True
                time.sleep(min(interval, remaining))
        yield target_path
    finally:
        try:
            if acquired:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


@contextmanager
def pixel_session(
    force: bool = False,
    browser: str = "chrome",
    lock_timeout: Optional[float] = None,
):
    """Context manager guaranteeing screen sleep, exclusive flock serialization, and CDP recovery/cleanup on exit."""
    if browser not in ("chrome", "chrome_beta"):
        raise ValueError(f"Unsupported browser {browser!r}; expected 'chrome' or 'chrome_beta'.")

    with _acquire_pixel_session_lock(timeout=lock_timeout):
        conflict, msg = check_printer_conflict()
        if conflict and not force:
            raise RuntimeError(f"Printer conflict guard active: {msg}. Pass --force to override.")

        heal_state = [False]
        token = _HOST2_HEAL_ATTEMPTED.set(heal_state)
        try:
            prefix, transport = get_adb_command_prefix()
            wake_and_unlock()
            _launch_requested_browser(browser)
            setup_cdp_forwarding()

            cdp_host = "127.0.0.1" if transport == "local" else HOST2_IP
            if not probe_cdp_version(cdp_host):
                log.warning(
                    "CDP health probe failed on http://%s:%s/json/version; forcing browser restart and ADB forward rebind",
                    cdp_host,
                    CDP_PORT,
                )
                force_stop_browsers(prefix=prefix)
                _launch_requested_browser(browser)
                setup_cdp_forwarding(remove_existing=True)

                if not probe_cdp_version(cdp_host):
                    if not heal_state[0]:
                        log.warning(
                            "CDP still unreachable on http://%s:%s/json/version; falling back to ensure_host2_adb()",
                            cdp_host,
                            CDP_PORT,
                        )
                        heal_state[0] = True
                        _recover_host2_adb()
                        prefix, transport = get_adb_command_prefix()
                        cdp_host = "127.0.0.1" if transport == "local" else HOST2_IP
                        setup_cdp_forwarding(remove_existing=True)

                    if not probe_cdp_version(cdp_host):
                        raise RuntimeError(
                            f"Chrome CDP unreachable at http://{cdp_host}:{CDP_PORT}/json/version after recovery."
                        )

            yield f"http://{cdp_host}:{CDP_PORT}"
        finally:
            try:
                sleep_screen()
            finally:
                _HOST2_HEAL_ATTEMPTED.reset(token)


def close_extra_tabs(context, keep_page=None) -> int:
    """Close all extraneous open tabs in a browser context, keeping only one."""
    closed = 0
    try:
        pages = context.pages
        target = keep_page if keep_page is not None else (pages[0] if pages else None)
        for p in pages:
            if p != target:
                try:
                    p.close()
                    closed += 1
                except Exception:
                    pass
    except Exception:
        pass
    return closed


def cleanup_tabs(keep_url: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Clean up open Chrome tabs over CDP, leaving at most one tab."""
    from playwright.sync_api import sync_playwright

    closed_count = 0
    remaining_url = None

    with pixel_session(force=force) as cdp_url:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(cdp_url)
            try:
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                pages = context.pages
                if not pages:
                    return {"closed_tabs": 0, "remaining_tab": None}

                keep_page = pages[0]
                if keep_url:
                    for pg in pages:
                        if keep_url.lower() in pg.url.lower():
                            keep_page = pg
                            break

                closed_count = close_extra_tabs(context, keep_page=keep_page)
                remaining_url = keep_page.url
            finally:
                browser.close()

    return {"closed_tabs": closed_count, "remaining_tab": remaining_url}


def browse_url(
    url: str,
    action: str = "text",
    output_path: Optional[str] = None,
    timeout_ms: int = 25000,
    force: bool = False,
    browser: str = "chrome",
) -> Dict[str, Any]:
    """Execute browsing action on Pixel 8 Pro Chrome / Chrome Beta over CDP."""
    from playwright.sync_api import sync_playwright

    result: Dict[str, Any] = {
        "url": url,
        "action": action,
        "browser": browser,
        "success": False,
        "title": None,
        "content": None,
        "cookies": None,
        "screenshot_path": None,
    }

    with pixel_session(force=force, browser=browser) as cdp_url:
        with sync_playwright() as p:
            pw_browser = p.chromium.connect_over_cdp(cdp_url)
            try:
                context = pw_browser.contexts[0] if pw_browser.contexts else pw_browser.new_context()
                
                # Pre-clean: close any extraneous background tabs before navigating
                close_extra_tabs(context)
                page = context.pages[0] if context.pages else context.new_page()

                # Navigate existing single page
                page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                time.sleep(1.5)  # Allow mobile JS bundles to settle

                result["title"] = page.title()
                result["current_url"] = page.url

                if action == "text":
                    result["content"] = page.inner_text("body")
                elif action == "html":
                    result["content"] = page.content()
                elif action == "cookies":
                    result["cookies"] = context.cookies()
                elif action == "screenshot":
                    out = output_path or "/workspace/data/pixel_browser_screenshot.png"
                    Path(out).parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=out)
                    result["screenshot_path"] = out

                result["success"] = True
            finally:
                # Post-clean: ensure any popups or newly spawned tabs during session are closed
                try:
                    close_extra_tabs(context, keep_page=page)
                except Exception:
                    pass
                pw_browser.close()

    return result


def main():
    parser = argparse.ArgumentParser(description="Pixel 8 Pro Mobile Browser Automation (ADB CDP)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # status
    subparsers.add_parser("status", help="Check Pixel 8 Pro hardware, battery, and camera status")

    # browse
    browse_p = subparsers.add_parser("browse", help="Navigate to URL and extract page text or DOM")
    browse_p.add_argument("url", help="Target URL to browse")
    browse_p.add_argument("--extract", choices=["text", "html", "cookies"], default="text", help="Content to extract")
    browse_p.add_argument("--timeout", type=int, default=25, help="Navigation timeout in seconds")
    browse_p.add_argument("--browser", choices=["chrome", "chrome_beta"], default="chrome", help="Target mobile browser (chrome or chrome_beta)")
    browse_p.add_argument("--force", action="store_true", help="Override active 3D printer camera conflict guard")

    # screenshot
    snap_p = subparsers.add_parser("screenshot", help="Capture full page screenshot on mobile Chrome")
    snap_p.add_argument("url", help="Target URL to capture")
    snap_p.add_argument("--output", "-o", default="/workspace/data/pixel_browser_screenshot.png", help="Output PNG path")
    snap_p.add_argument("--timeout", type=int, default=25, help="Navigation timeout in seconds")
    snap_p.add_argument("--browser", choices=["chrome", "chrome_beta"], default="chrome", help="Target mobile browser (chrome or chrome_beta)")
    snap_p.add_argument("--force", action="store_true", help="Override active 3D printer camera conflict guard")

    # cleanup-tabs
    clean_p = subparsers.add_parser("cleanup-tabs", help="Close all open tabs except the primary tab")
    clean_p.add_argument("--keep-url", default=None, help="Substring of URL to preserve if present")
    clean_p.add_argument("--force", action="store_true", help="Override active 3D printer camera conflict guard")

    args = parser.parse_args()

    if args.command == "status":
        st = get_device_status()
        print(json.dumps(st, indent=2))
        sys.exit(0)

    elif args.command == "cleanup-tabs":
        res = cleanup_tabs(keep_url=args.keep_url, force=args.force)
        print(json.dumps(res, indent=2))
        sys.exit(0)

    elif args.command == "browse":
        res = browse_url(
            url=args.url,
            action=args.extract,
            timeout_ms=args.timeout * 1000,
            force=args.force,
            browser=args.browser,
        )
        if not res["success"]:
            print(json.dumps(res, indent=2), file=sys.stderr)
            sys.exit(1)
        print(f"Title: {res.get('title')}")
        print(f"URL: {res.get('current_url')}")
        if args.extract == "cookies":
            print(json.dumps(res.get("cookies", []), indent=2))
        else:
            print("\n--- Extracted Content ---")
            print(res.get("content", ""))

    elif args.command == "screenshot":
        res = browse_url(
            url=args.url,
            action="screenshot",
            output_path=args.output,
            timeout_ms=args.timeout * 1000,
            force=args.force,
            browser=args.browser,
        )
        if not res["success"]:
            print(json.dumps(res, indent=2), file=sys.stderr)
            sys.exit(1)
        print(f"Screenshot captured: {res.get('screenshot_path')} (Page Title: {res.get('title')})")


if __name__ == "__main__":
    main()
