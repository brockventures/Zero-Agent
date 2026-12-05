#!/usr/bin/env python3
"""Unit and live HTTP hub tests for PULSE (RFC 5737 documentation IPs only)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
if str(WORKSPACE_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT / "tools"))

import pulse_db
import pulse_hub
import pulse_worker


class TestPulseDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "pulse.db"
        pulse_db.init_db(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shard_heartbeat_and_list(self) -> None:
        pulse_db.upsert_shard_heartbeat(
            shard_id="desktop-gpu",
            hostname="DeskNode01",
            lan_ip="198.51.100.42",
            capabilities=["rtx3060ti", "lm-studio"],
            status="online",
            db_path=self.db_path,
        )
        shards = pulse_db.list_shards(db_path=self.db_path)
        self.assertEqual(len(shards), 1)
        self.assertEqual(shards[0]["shard_id"], "desktop-gpu")
        self.assertEqual(shards[0]["status"], "online")
        self.assertIn("rtx3060ti", shards[0]["capabilities"])

    def test_enqueue_claim_defer_and_reply(self) -> None:
        msg = pulse_db.enqueue_message(
            from_shard="prime",
            to_shard="desktop-gpu",
            body="Render a skyline",
            mode="task",
            kind="local_image",
            idempotency_key="idem-001",
            db_path=self.db_path,
        )
        dup = pulse_db.enqueue_message(
            from_shard="prime",
            to_shard="desktop-gpu",
            body="Render a skyline",
            idempotency_key="idem-001",
            db_path=self.db_path,
        )
        self.assertEqual(msg["msg_id"], dup["msg_id"])

        claimed = pulse_db.fetch_inbox("desktop-gpu", claim=True, db_path=self.db_path)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["status"], "claimed")

        # Already claimed, so second claim returns empty
        self.assertEqual(pulse_db.fetch_inbox("desktop-gpu", claim=True, db_path=self.db_path), [])

        deferred = pulse_db.defer_message(msg["msg_id"], "Busy gaming", db_path=self.db_path)
        self.assertIsNotNone(deferred)
        assert deferred is not None
        self.assertEqual(deferred["status"], "deferred")
        self.assertEqual(deferred["defer_reason"], "Busy gaming")

        # Without include_deferred, inbox skips deferred jobs
        self.assertEqual(pulse_db.fetch_inbox("desktop-gpu", claim=True, include_deferred=False, db_path=self.db_path), [])
        # With include_deferred=True (once idle), inbox re-claims it
        reclaimed = pulse_db.fetch_inbox("desktop-gpu", claim=True, include_deferred=True, db_path=self.db_path)
        self.assertEqual(len(reclaimed), 1)

        done = pulse_db.reply_message(msg["msg_id"], "Saved output.png", status="done", db_path=self.db_path)
        self.assertIsNotNone(done)
        assert done is not None
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result_text"], "Saved output.png")

    def test_hop_count_guard(self) -> None:
        with self.assertRaises(ValueError):
            pulse_db.enqueue_message(
                from_shard="prime",
                to_shard="desktop-gpu",
                body="loop",
                hop_count=pulse_db.MAX_HOP_COUNT + 1,
                db_path=self.db_path,
            )


class TestPulseHubHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "pulse_http.db"
        self.token = "test-pulse-secret-token"
        self.server = pulse_hub.PulseHTTPServer(
            ("127.0.0.1", 0),
            db_path=self.db_path,
            token_override=self.token,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _req(
        self,
        path: str,
        method: str = "GET",
        payload: dict | None = None,
        token: str | None = None,
    ) -> tuple[int, dict]:
        headers = {"Accept": "application/json", "X-Shard-ID": "desktop-gpu"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_auth_and_lan_ip_checks(self) -> None:
        self.assertTrue(pulse_hub.is_private_lan_ip("127.0.0.1"))
        self.assertTrue(pulse_hub.is_private_lan_ip("10.0.0.5"))
        self.assertFalse(pulse_hub.is_private_lan_ip("8.8.8.8"))

        code, _ = self._req("/v1/shards", token=None)
        self.assertEqual(code, 401)
        code, _ = self._req("/v1/shards", token="wrong-token")
        self.assertEqual(code, 403)
        code, body = self._req("/v1/shards", token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(body["shards"], [])

    def test_long_poll_wakes_on_defer(self) -> None:
        def defer_soon() -> None:
            time.sleep(0.4)
            inbox = pulse_db.fetch_inbox("desktop-gpu", claim=True, db_path=self.db_path)
            if inbox:
                pulse_db.defer_message(inbox[0]["msg_id"], "Gaming active", db_path=self.db_path)

        t = threading.Thread(target=defer_soon, daemon=True)
        t.start()

        code, resp = self._req(
            "/v1/messages?wait=5",
            method="POST",
            payload={
                "from_shard": "prime",
                "to_shard": "desktop-gpu",
                "mode": "task",
                "kind": "local_image",
                "body": "draw a cat",
            },
            token=self.token,
        )
        t.join(timeout=2)
        self.assertEqual(code, 200)
        self.assertEqual(resp["status"], "deferred")
        self.assertEqual(resp["defer_reason"], "Gaming active")


class TestPulseWorkerAndAudit(unittest.TestCase):
    def test_parse_nvidia_smi_detects_game(self) -> None:
        sample = """
|    0   N/A  N/A           11860    C+G   ...cord\\app-1.0.9271\\Discord.exe      N/A      |
|    0   N/A  N/A           12848    C+G   ...4\\Palworld-Win64-Shipping.exe      N/A      |
|    0   N/A  N/A            6844    C+G   C:\\Windows\\explorer.exe               N/A      |
"""
        procs = pulse_worker.parse_nvidia_smi_processes(sample)
        self.assertIn("palworld-win64-shipping.exe", procs)
        intensive = [p for p in procs if p not in pulse_worker.BENIGN_GPU_PROCESSES]
        self.assertEqual(intensive, ["palworld-win64-shipping.exe"])

    def test_format_audit_lines_single_line(self) -> None:
        from tools import bridge_pulse

        msg = {
            "msg_id": "pls-123-abcd",
            "from_shard": "prime",
            "to_shard": "desktop-gpu",
            "mode": "task",
            "kind": "local_image",
            "body": "generate a skyline\nwith rain",
            "status": "deferred",
            "defer_reason": "PC GPU is busy gaming",
            "result_text": "Saved output.png",
        }
        line1 = bridge_pulse.format_audit_line(msg, phase="initial")
        line2 = bridge_pulse.format_audit_line(msg, phase="reply")
        self.assertNotIn("\n", line1)
        self.assertNotIn("\n", line2)
        self.assertIn("PULSE", line1)
        self.assertIn("deferred", line2)

    def test_extract_stream_json_text(self) -> None:
        from tools import bridge_pulse

        sample = (
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Working..."}]}}\n'
            '{"type":"result","result":"Handshake confirmed: desktop-gpu is online."}\n'
        )
        self.assertEqual(
            bridge_pulse._extract_stream_json_text(sample),
            "Handshake confirmed: desktop-gpu is online.",
        )
        agy_event_sample = (
            '{"event":"result","result":{"conversation_id":"abc","status":"OK","response":"Prime sees desktop-gpu."}}\n'
        )
        self.assertEqual(
            bridge_pulse._extract_stream_json_text(agy_event_sample),
            "Prime sees desktop-gpu.",
        )


if __name__ == "__main__":
    unittest.main()
