#!/usr/bin/env python3
"""Headless Browser Tool for Zero.

Interfaces with headless Browserless Chromium container (via BROWSERLESS_URL).
Supports:
- Rendered HTML content fetching (JS execution)
- Full-page or viewport screenshots (saved to file)
- Structured element scraping
- Health checks
- Automatic container default-gateway CDP discovery and Playwright fallback
"""

import argparse
import contextlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _extract_host_2_from_ha_url(ha_url: str | None) -> str | None:
    if not ha_url:
        return None
    hostname = urllib.parse.urlparse(ha_url).hostname
    if not hostname:
        return None
    parts = hostname.split(".")
    if len(parts) == 4 and parts[-1] == "82":
        return ".".join([*parts[:3], "84"])
    return None


def _resolve_host_2() -> str:
    host_2 = os.environ.get("NAS_HOST_2_IP")
    if host_2:
        return host_2

    if os.path.exists("/secrets/env.json"):
        with (
            contextlib.suppress(OSError, json.JSONDecodeError, ValueError, AttributeError),
            open("/secrets/env.json", encoding="utf-8") as f,
        ):
            d = json.load(f)
            if d.get("NAS_HOST_2_IP"):
                return d["NAS_HOST_2_IP"]
            derived = _extract_host_2_from_ha_url(d.get("HA_BASE_URL"))
            if derived:
                return derived

    if os.path.exists("/secrets/ha.json"):
        with (
            contextlib.suppress(OSError, json.JSONDecodeError, ValueError, AttributeError),
            open("/secrets/ha.json", encoding="utf-8") as f,
        ):
            d = json.load(f)
            derived = _extract_host_2_from_ha_url(d.get("url"))
            if derived:
                return derived

    return "127.0.0.1"


HOST_2_IP = _resolve_host_2()
BROWSERLESS_URL = os.environ.get("BROWSERLESS_URL", f"http://{HOST_2_IP}:3000")
TIMEOUT = 45


def _get_default_gateway_ip() -> str | None:
    """Parse /proc/net/route for the IPv4 default gateway (Destination 00000000)."""
    try:
        with open("/proc/net/route", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None

    for line in lines[1:]:
        fields = line.strip().split()
        if len(fields) < 3:
            continue
        destination, gateway_hex = fields[1], fields[2]
        if destination.upper() != "00000000":
            continue
        if len(gateway_hex) != 8 or gateway_hex.upper() == "00000000":
            continue
        try:
            octets = [str(int(gateway_hex[i : i + 2], 16)) for i in (6, 4, 2, 0)]
        except ValueError:
            continue
        return ".".join(octets)
    return None


def _probe_browserless_version(base_url: str, timeout: float = 1.5) -> bool:
    """Return True if <base_url>/json/version responds with HTTP 2xx."""
    probe_url = f"{base_url.rstrip('/')}/json/version"
    req = urllib.request.Request(probe_url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if isinstance(status, int):
                return 200 <= status < 300
            return True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _discover_browserless_url(port: int = 3000, timeout: float = 1.5) -> tuple[str, bool]:
    """Discover a reachable Browserless HTTP base URL and whether it responded to /json/version."""
    explicit_url = os.environ.get("BROWSERLESS_URL", "").strip()
    if explicit_url:
        return explicit_url.rstrip("/"), True

    host_2 = _resolve_host_2()
    docker_gateway = os.environ.get("DOCKER_GATEWAY_IP", "").strip() or None
    candidates: list[str] = []
    seen: set[str] = set()
    for host in (_get_default_gateway_ip(), docker_gateway, "127.0.0.1", host_2):
        if host and host not in seen:
            seen.add(host)
            candidates.append(host)

    for host in candidates:
        base_url = f"http://{host}:{port}"
        if _probe_browserless_version(base_url, timeout=timeout):
            return base_url, True

    return f"http://{host_2}:{port}", False


def resolve_browserless_url(port: int = 3000, timeout: float = 1.5) -> str:
    """Resolve Browserless HTTP base URL from BROWSERLESS_URL or container gateway probes."""
    base_url, _ = _discover_browserless_url(port=port, timeout=timeout)
    return base_url


def _get_active_browserless_url() -> str:
    explicit_url = os.environ.get("BROWSERLESS_URL", "").strip()
    if explicit_url:
        return explicit_url.rstrip("/")
    return resolve_browserless_url()


def _to_cdp_ws_url(url: str) -> str:
    """Convert an HTTP(S) or WS(S) Browserless URL into a CDP WebSocket URL."""
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme == "http":
        scheme = "ws"
    elif scheme == "https":
        scheme = "wss"
    path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, parsed.query, parsed.fragment))


def _launch_local_chromium(playwright_instance: Any, launch_args: list[str] | None = None) -> Any:
    launch_kwargs: dict[str, Any] = {"headless": True}
    if launch_args is not None:
        launch_kwargs["args"] = launch_args
    return playwright_instance.chromium.launch(**launch_kwargs)


def open_chromium_browser(
    playwright_instance: Any,
    launch_args: list[str] | None = None,
    cdp_timeout_ms: int = 10000,
) -> Any:
    """Open a Playwright Chromium browser locally or via Browserless CDP auto-discovery."""
    explicit_url = os.environ.get("BROWSERLESS_URL", "").strip()
    if explicit_url:
        ws_url = _to_cdp_ws_url(explicit_url)
        try:
            return playwright_instance.chromium.connect_over_cdp(ws_url, timeout=cdp_timeout_ms)
        except Exception as cdp_err:  # noqa: BLE001
            try:
                return _launch_local_chromium(playwright_instance, launch_args)
            except Exception as launch_err:
                msg = (
                    f"Browserless CDP connect via BROWSERLESS_URL ({ws_url}) failed ({cdp_err}) "
                    f"and local Chromium launch failed ({launch_err})"
                )
                raise RuntimeError(msg) from launch_err

    try:
        return _launch_local_chromium(playwright_instance, launch_args)
    except Exception as launch_err:
        base_url, reachable = _discover_browserless_url()
        if not reachable:
            msg = (
                f"Local Chromium launch failed ({launch_err}) and no reachable Browserless CDP "
                f"endpoint responded to /json/version (last candidate: {base_url})"
            )
            raise RuntimeError(msg) from launch_err
        ws_url = _to_cdp_ws_url(base_url)
        try:
            return playwright_instance.chromium.connect_over_cdp(ws_url, timeout=cdp_timeout_ms)
        except Exception as cdp_err:
            msg = (
                f"Local Chromium launch failed ({launch_err}) and Browserless CDP connect "
                f"to {ws_url} failed ({cdp_err})"
            )
            raise RuntimeError(msg) from cdp_err


def get_content(url: str, wait_for_selector: str | None = None, wait_for_timeout: int = 1000) -> str:
    """Fetch fully rendered HTML after JavaScript execution."""
    payload: dict[str, Any] = {"url": url}
    if wait_for_selector:
        payload["waitForSelector"] = wait_for_selector
    if wait_for_timeout:
        payload["waitForTimeout"] = wait_for_timeout

    base_url = _get_active_browserless_url()
    req = urllib.request.Request(
        f"{base_url}/content",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8")


def take_screenshot(
    url: str,
    output_path: str,
    full_page: bool = True,
    wait_for_selector: str | None = None,
    wait_for_timeout: int = 1000,
) -> str:
    """Capture a rendered screenshot of a web page and save to disk."""
    payload: dict[str, Any] = {
        "url": url,
        "options": {
            "fullPage": full_page,
            "type": "png",
        },
    }
    if wait_for_selector:
        payload["waitForSelector"] = wait_for_selector
    if wait_for_timeout:
        payload["waitForTimeout"] = wait_for_timeout

    base_url = _get_active_browserless_url()
    req = urllib.request.Request(
        f"{base_url}/screenshot",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = resp.read()
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(data)
        return output_path


def scrape_elements(url: str, selectors: list[str]) -> dict[str, Any]:
    """Scrape specific CSS selectors from a rendered page."""
    payload = {
        "url": url,
        "elements": [{"selector": s} for s in selectors],
    }
    base_url = _get_active_browserless_url()
    req = urllib.request.Request(
        f"{base_url}/scrape",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_health() -> dict[str, Any]:
    """Check health and concurrency status of the browserless container."""
    base_url = _get_active_browserless_url()
    req = urllib.request.Request(f"{base_url}/pressure")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Zero Headless Browser Tool")
    subparsers = parser.add_subparsers(dest="command")

    # Content
    p_content = subparsers.add_parser("content")
    p_content.add_argument("url")
    p_content.add_argument("--wait-selector")
    p_content.add_argument("--wait-ms", type=int, default=1000)

    # Screenshot
    p_shot = subparsers.add_parser("screenshot")
    p_shot.add_argument("url")
    p_shot.add_argument("output")
    p_shot.add_argument("--viewport-only", action="store_true")
    p_shot.add_argument("--wait-selector")
    p_shot.add_argument("--wait-ms", type=int, default=1000)

    # Health
    p_health = subparsers.add_parser("health")

    args = parser.parse_args()

    if args.command == "health":
        print(json.dumps(check_health(), indent=2))
    elif args.command == "content":
        print(get_content(args.url, args.wait_selector, args.wait_ms))
    elif args.command == "screenshot":
        out = take_screenshot(
            args.url,
            args.output,
            full_page=not args.viewport_only,
            wait_for_selector=args.wait_selector,
            wait_for_timeout=args.wait_ms,
        )
        print(f"Screenshot saved to: {out}")
    else:
        parser.print_help()
