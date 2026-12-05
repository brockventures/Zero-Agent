#!/usr/bin/env python3
"""
pulse.py - Unified CLI Client for PULSE (Peer Uplink for LAN Shard Exchange).

Works identically on Zero Prime (Host 2) and any Zero shard (desktop-gpu, laptop-medic, etc.).
Resolves PULSE_HUB_URL, PULSE_TOKEN, and PULSE_SHARD_ID dynamically from environment
variables or /secrets/env.json (never hardcoding private LAN IPs in tracked code).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_PULSE_PORT = 8765


def _load_secrets() -> dict[str, Any]:
    """Merge shared Zero-Vault env.json with per-shard ~/.zero/pulse.json overrides."""
    merged: dict[str, Any] = {}
    candidates = [Path("/secrets/env.json")]
    if os.name == "nt":
        candidates.append(Path("C:/secrets/env.json"))
    try:
        candidates.append(Path.home() / ".zero" / "pulse.json")
    except RuntimeError:
        pass
    for path in candidates:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except Exception:
                continue
    return merged


def resolve_pulse_config() -> tuple[str, str, str]:
    """Return (hub_url, token, shard_id) without hardcoding private LAN IPs."""
    secrets = _load_secrets()

    hub_url = (
        os.environ.get("PULSE_HUB_URL")
        or str(secrets.get("PULSE_HUB_URL") or "")
    ).strip()

    if not hub_url:
        host = (
            os.environ.get("PULSE_HUB_HOST")
            or str(secrets.get("PULSE_HUB_HOST") or "")
            or os.environ.get("NAS_HOST_2_IP")
            or str(secrets.get("NAS_HOST_2_IP") or "")
            or "127.0.0.1"
        ).strip()
        port = str(os.environ.get("PULSE_HUB_PORT") or secrets.get("PULSE_HUB_PORT") or DEFAULT_PULSE_PORT).strip()
        hub_url = f"http://{host}:{port}"

    token = (
        os.environ.get("PULSE_TOKEN")
        or str(secrets.get("PULSE_TOKEN") or "")
    ).strip()

    default_shard = "prime" if Path("/app/bridge.py").exists() else socket.gethostname().lower()
    shard_id = (
        os.environ.get("PULSE_SHARD_ID")
        or str(secrets.get("PULSE_SHARD_ID") or "")
        or default_shard
    ).strip()

    return hub_url.rstrip("/"), token, shard_id


def pulse_request(
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
    shard_override: str = "",
) -> tuple[int, Any]:
    hub_url, token, shard_id = resolve_pulse_config()
    effective_shard = shard_override.strip() or shard_id
    headers = {
        "Accept": "application/json",
        "X-Shard-ID": effective_shard,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(f"{hub_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw) if raw.strip() else {"error": str(exc)}
        except json.JSONDecodeError:
            return exc.code, {"error": raw or str(exc)}
    except Exception as exc:
        return 0, {"error": str(exc)}


def cmd_shards(args: argparse.Namespace) -> int:
    code, data = pulse_request("/v1/shards", timeout=10.0)
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def cmd_heartbeat(args: argparse.Namespace) -> int:
    _, _, default_shard = resolve_pulse_config()
    shard = args.shard or default_shard
    caps = [c.strip() for c in args.capabilities.split(",") if c.strip()] if args.capabilities else []
    payload = {
        "shard_id": shard,
        "hostname": socket.gethostname(),
        "status": args.status,
        "capabilities": caps,
        "meta": json.loads(args.meta) if args.meta else {},
    }
    code, data = pulse_request("/v1/shards/heartbeat", method="POST", payload=payload, shard_override=shard)
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def cmd_send(args: argparse.Namespace) -> int:
    _, _, default_shard = resolve_pulse_config()
    from_shard = args.from_shard or default_shard
    payload = {
        "from_shard": from_shard,
        "to_shard": args.to,
        "mode": args.mode,
        "kind": args.kind,
        "body": args.body,
        "payload": json.loads(args.payload) if args.payload else {},
        "ttl_seconds": args.ttl,
        "idempotency_key": args.idempotency_key or "",
    }
    qs = f"?wait={int(args.wait)}" if args.wait and args.wait > 0 else ""
    timeout = max(20.0, float(args.wait or 0) + 15.0)
    code, data = pulse_request(
        f"/v1/messages{qs}",
        method="POST",
        payload=payload,
        timeout=timeout,
        shard_override=from_shard,
    )
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def cmd_inbox(args: argparse.Namespace) -> int:
    _, _, default_shard = resolve_pulse_config()
    shard = args.shard or default_shard
    params = urllib.parse.urlencode(
        {
            "shard": shard,
            "claim": "1" if args.claim else "0",
            "include_deferred": "1" if args.include_deferred else "0",
            "limit": str(args.limit),
        }
    )
    code, data = pulse_request(f"/v1/messages/inbox?{params}", shard_override=shard)
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def cmd_reply(args: argparse.Namespace) -> int:
    payload = {
        "result_text": args.text,
        "status": args.status,
        "result": json.loads(args.meta) if args.meta else {},
    }
    code, data = pulse_request(f"/v1/messages/{args.msg_id}/reply", method="POST", payload=payload)
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def cmd_defer(args: argparse.Namespace) -> int:
    code, data = pulse_request(
        f"/v1/messages/{args.msg_id}/defer",
        method="POST",
        payload={"reason": args.reason},
    )
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def cmd_get(args: argparse.Namespace) -> int:
    code, data = pulse_request(f"/v1/messages/{args.msg_id}")
    print(json.dumps(data, indent=2))
    return 0 if 200 <= code < 300 else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="PULSE - Zero LAN Shard Exchange CLI")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("shards", help="List registered Zero shards and live status")

    ph = sub.add_parser("heartbeat", help="Register or update a shard heartbeat")
    ph.add_argument("--shard", default="", help="Shard ID override")
    ph.add_argument("--status", default="online", help="online | busy_gaming | busy")
    ph.add_argument("--capabilities", default="", help="Comma-separated capabilities")
    ph.add_argument("--meta", default="", help="Optional JSON metadata string")

    ps = sub.add_parser("send", help="Send a message to Zero Prime or another shard")
    ps.add_argument("body", help="Message text or prompt")
    ps.add_argument("--to", required=True, help="Target shard ID (e.g. prime, desktop-gpu)")
    ps.add_argument("--from-shard", default="", help="Sender shard ID override")
    ps.add_argument("--mode", default="task", choices=["notify", "task", "query"])
    ps.add_argument("--kind", default="agent", help="agent | local_text | local_image | status")
    ps.add_argument("--payload", default="", help="Optional JSON object with structured parameters")
    ps.add_argument("--ttl", type=int, default=3600, help="Message TTL in seconds")
    ps.add_argument("--wait", type=int, default=0, help="Long-poll seconds to wait for reply/deferral")
    ps.add_argument("--idempotency-key", default="", help="Optional dedupe key")

    pi = sub.add_parser("inbox", help="Fetch queued messages for a shard")
    pi.add_argument("--shard", default="", help="Shard ID override")
    pi.add_argument("--claim", action="store_true", help="Atomically claim messages")
    pi.add_argument("--include-deferred", action="store_true", help="Include deferred messages")
    pi.add_argument("--limit", type=int, default=10)

    pr = sub.add_parser("reply", help="Reply to a message")
    pr.add_argument("msg_id", help="Message ID")
    pr.add_argument("text", help="Reply text")
    pr.add_argument("--status", default="done", choices=["done", "failed"])
    pr.add_argument("--meta", default="", help="Optional JSON result metadata")

    pd = sub.add_parser("defer", help="Defer a message until the shard is idle")
    pd.add_argument("msg_id", help="Message ID")
    pd.add_argument("reason", help="Human-readable deferral reason")

    pg = sub.add_parser("get", help="Fetch current status and reply of a message")
    pg.add_argument("msg_id", help="Message ID")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    handlers = {
        "shards": cmd_shards,
        "heartbeat": cmd_heartbeat,
        "send": cmd_send,
        "inbox": cmd_inbox,
        "reply": cmd_reply,
        "defer": cmd_defer,
        "get": cmd_get,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
