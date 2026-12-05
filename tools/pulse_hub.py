#!/usr/bin/env python3
"""
pulse_hub.py - LAN-only HTTP Hub for PULSE (Peer Uplink for LAN Shard Exchange).

Runs as a lightweight standalone service (e.g. sibling container on Host 2 port 8765)
backed by shared WAL SQLite (/workspace/data/pulse.db). Enforces RFC 1918 private LAN
source checks and Bearer token authentication from /secrets/env.json (PULSE_TOKEN).
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
if str(WORKSPACE_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT / "tools"))

import pulse_db

MAX_BODY_BYTES = 256 * 1024
MAX_WAIT_SECONDS = 180


def load_pulse_token() -> str:
    env_tok = (os.environ.get("PULSE_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    for path in (Path("/secrets/env.json"), Path("C:/secrets/env.json")):
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                tok = str(data.get("PULSE_TOKEN") or "").strip()
                if tok:
                    return tok
            except Exception:
                continue
    return ""


def is_private_lan_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        mapped = ip.ipv4_mapped
        return mapped.is_loopback or mapped.is_private
    return False


class PulseHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        db_path: Path | str = pulse_db.DEFAULT_DB_PATH,
        token_override: str | None = None,
        allow_no_auth: bool = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.token_override = token_override
        self.allow_no_auth = allow_no_auth
        pulse_db.init_db(self.db_path)
        super().__init__(server_address, PulseRequestHandler)

    def expected_token(self) -> str:
        if self.token_override is not None:
            return self.token_override
        return load_pulse_token()


class PulseRequestHandler(BaseHTTPRequestHandler):
    server: PulseHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stdout.write(f"[PULSE Hub] {self.client_address[0]} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_lan_and_auth(self) -> bool:
        client_ip = self.client_address[0]
        if not is_private_lan_ip(client_ip):
            self._send_json(403, {"error": "Forbidden: private LAN access only"})
            return False

        expected = self.server.expected_token()
        if not expected:
            if self.server.allow_no_auth:
                return True
            self._send_json(503, {"error": "PULSE_TOKEN is not configured on hub"})
            return False

        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if not auth_hdr.startswith("Bearer "):
            self._send_json(401, {"error": "Missing Bearer token"})
            return False
        provided = auth_hdr[7:].strip()
        if not hmac.compare_digest(provided, expected):
            self._send_json(403, {"error": "Invalid Bearer token"})
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "Payload too large"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return parsed

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            if not is_private_lan_ip(self.client_address[0]):
                self._send_json(403, {"error": "Forbidden"})
                return
            self._send_json(200, {"ok": True, "service": "pulse-hub"})
            return

        if not self._check_lan_and_auth():
            return

        if path == "/v1/shards":
            shards = pulse_db.list_shards(db_path=self.server.db_path)
            self._send_json(200, {"shards": shards})
            return

        if path == "/v1/messages/inbox":
            shard = (qs.get("shard", [""])[0] or self.headers.get("X-Shard-ID") or "").strip()
            if not shard:
                self._send_json(400, {"error": "Missing 'shard' query param or X-Shard-ID header"})
                return
            claim = qs.get("claim", ["0"])[0] in ("1", "true", "yes")
            include_deferred = qs.get("include_deferred", ["0"])[0] in ("1", "true", "yes")
            try:
                limit = max(1, min(50, int(qs.get("limit", ["10"])[0])))
            except ValueError:
                limit = 10
            msgs = pulse_db.fetch_inbox(
                to_shard=shard,
                claim=claim,
                claimed_by=shard,
                include_deferred=include_deferred,
                limit=limit,
                db_path=self.server.db_path,
            )
            self._send_json(200, {"shard": shard, "messages": msgs})
            return

        if path.startswith("/v1/messages/"):
            msg_id = path.split("/", 3)[3]
            msg = pulse_db.get_message(msg_id, db_path=self.server.db_path)
            if not msg:
                self._send_json(404, {"error": f"Message not found: {msg_id}"})
                return
            self._send_json(200, msg)
            return

        self._send_json(404, {"error": f"Not found: {path}"})

    def do_POST(self) -> None:
        if not self._check_lan_and_auth():
            return

        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        qs = urllib.parse.parse_qs(parsed.query)
        body = self._read_json_body()
        if body is None:
            return

        if path == "/v1/shards/heartbeat":
            shard_id = str(body.get("shard_id") or self.headers.get("X-Shard-ID") or "").strip()
            if not shard_id:
                self._send_json(400, {"error": "Missing shard_id"})
                return
            shard = pulse_db.upsert_shard_heartbeat(
                shard_id=shard_id,
                hostname=str(body.get("hostname") or ""),
                lan_ip=str(body.get("lan_ip") or self.client_address[0]),
                capabilities=list(body.get("capabilities") or []),
                status=str(body.get("status") or "online"),
                meta=dict(body.get("meta") or {}),
                db_path=self.server.db_path,
            )
            self._send_json(200, shard)
            return

        if path == "/v1/messages":
            from_shard = str(body.get("from_shard") or self.headers.get("X-Shard-ID") or "unknown").strip()
            to_shard = str(body.get("to_shard") or "").strip()
            text = str(body.get("body") or "").strip()
            if not to_shard or not text:
                self._send_json(400, {"error": "Missing required fields: to_shard, body"})
                return
            try:
                msg = pulse_db.enqueue_message(
                    from_shard=from_shard,
                    to_shard=to_shard,
                    body=text,
                    mode=str(body.get("mode") or "task"),
                    kind=str(body.get("kind") or "agent"),
                    payload=dict(body.get("payload") or {}),
                    correlation_id=str(body.get("correlation_id") or ""),
                    reply_to=str(body.get("reply_to") or ""),
                    idempotency_key=str(body.get("idempotency_key") or ""),
                    hop_count=int(body.get("hop_count") or 0),
                    ttl_seconds=int(body.get("ttl_seconds") or pulse_db.DEFAULT_TTL_SECONDS),
                    db_path=self.server.db_path,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return

            wait_s = 0
            try:
                wait_s = max(0, min(MAX_WAIT_SECONDS, int(qs.get("wait", ["0"])[0])))
            except ValueError:
                wait_s = 0

            if wait_s > 0:
                deadline = time.time() + wait_s
                while time.time() < deadline:
                    latest = pulse_db.get_message(msg["msg_id"], db_path=self.server.db_path)
                    if latest and latest["status"] in ("done", "failed", "deferred", "expired"):
                        self._send_json(200, latest)
                        return
                    time.sleep(0.5)
                latest = pulse_db.get_message(msg["msg_id"], db_path=self.server.db_path) or msg
                self._send_json(202, latest)
                return

            self._send_json(201, msg)
            return

        if path.startswith("/v1/messages/") and path.endswith("/reply"):
            parts = path.split("/")
            msg_id = parts[3] if len(parts) >= 5 else ""
            if not msg_id:
                self._send_json(400, {"error": "Missing msg_id"})
                return
            try:
                updated = pulse_db.reply_message(
                    msg_id=msg_id,
                    result_text=str(body.get("result_text") or ""),
                    status=str(body.get("status") or "done"),
                    result_meta=dict(body.get("result") or {}),
                    db_path=self.server.db_path,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if not updated:
                self._send_json(404, {"error": f"Message not found: {msg_id}"})
                return
            self._send_json(200, updated)
            return

        if path.startswith("/v1/messages/") and path.endswith("/defer"):
            parts = path.split("/")
            msg_id = parts[3] if len(parts) >= 5 else ""
            if not msg_id:
                self._send_json(400, {"error": "Missing msg_id"})
                return
            updated = pulse_db.defer_message(
                msg_id=msg_id,
                reason=str(body.get("reason") or "Shard is currently busy; queued until idle."),
                db_path=self.server.db_path,
            )
            if not updated:
                self._send_json(404, {"error": f"Message not found: {msg_id}"})
                return
            self._send_json(200, updated)
            return

        self._send_json(404, {"error": f"Not found: {path}"})


def main() -> int:
    parser = argparse.ArgumentParser(description="PULSE LAN HTTP Hub")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", default=str(pulse_db.DEFAULT_DB_PATH))
    parser.add_argument("--allow-no-auth", action="store_true")
    args = parser.parse_args()

    server = PulseHTTPServer(
        (args.host, args.port),
        db_path=args.db,
        allow_no_auth=args.allow_no_auth,
    )
    print(f"[PULSE Hub] Listening on http://{args.host}:{args.port} (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
