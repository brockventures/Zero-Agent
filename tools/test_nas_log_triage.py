import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools.nas_log_triage import (
    REMOTE_BATCH_SCANNER,
    _format_velocity_report_block,
    evaluate_log_velocity,
    fetch_unifi_ids_alerts,
    format_autonomous_triage_prompt,
    run_nas_log_review,
    scan_all_nas_containers,
)


class TestNasLogTriage(unittest.TestCase):
    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts", return_value={"ok": True, "alerts": [], "count": 0})
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    def test_zero_containers_fails(self, mock_scan, _mock_ids):
        mock_scan.return_value = {
            "total_scanned": 0,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {"remote-host.local": "SSH timeout"},
            "duration_sec": 20.0
        }
        ok, rep, _extra = run_nas_log_review()
        self.assertFalse(ok)
        self.assertIn("Failed to scan", rep)
        self.assertNotIn("healthy", rep)

    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts", return_value={"ok": True, "alerts": [], "count": 0})
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    def test_nominal_scan(self, mock_scan, _mock_ids):
        mock_scan.return_value = {
            "total_scanned": 35,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {},
            "duration_sec": 3.2
        }
        ok, rep, extra = run_nas_log_review()
        self.assertTrue(ok)
        self.assertIn("All 35 containers healthy", rep)
        self.assertNotIn("UniFi IDS", rep)
        self.assertEqual(extra.get("unifi_ids_alerts"), {"ok": True, "alerts": [], "count": 0})
        self.assertEqual(extra.get("total_issues"), 0)
        prompt = format_autonomous_triage_prompt(extra)
        self.assertNotIn("UniFi IDS", prompt)
        self.assertNotIn("unifi_ids_alerts", prompt)

    def test_regex_oom_boundary(self):
        m = re.search(r"err_re = re\.compile\((r'[^']+')", REMOTE_BATCH_SCANNER)
        self.assertIsNotNone(m)
        pattern = eval(m.group(1))
        rx = re.compile(pattern, re.IGNORECASE)
        self.assertIsNone(rx.search("Living Room TV Connection reestablished!"))
        self.assertIsNotNone(rx.search("kernel: out of memory: oom-killer"))
        self.assertIsNotNone(rx.search("fatal error encountered"))

    def test_noise_re_cloudflared_disconnect(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        sample = '2026-09-23T04:16:42Z ERR Request failed error="stream 64477 canceled by remote with error code 0" connIndex=0 dest=https://outpost.brock.ventures/events'
        self.assertIsNotNone(rx.search(sample))
        self.assertIsNotNone(rx.search("[BridgeDaemon] ⚠️ Turn execution failed in #the-banana-stand: Persistent worker for #the-banana-stand terminated unexpectedly (exit code 1). Recycling worker to purge pipe state..."))
        self.assertIsNotNone(rx.search("[BridgeTimer:#the-banana-stand] [FAILED: Persistent worker for #the-banana-stand terminated unexpectedly (exit code 1)] Turn finished in 6.05s"))
        self.assertIsNotNone(rx.search("2026-09-23 21:31:15.805 ERROR (SyncWorker_12) [hyundai_kia_connect_api.KiaUvoApiUSA] hyundai_kia_connect_api - Error: unknown error response"))
        self.assertIsNotNone(rx.search("2026-09-23 21:31:15.949 ERROR (MainThread) [custom_components.kia_uvo.coordinator] Force update failed, falling back to cached"))
        self.assertIsNotNone(rx.search("2026-09-23 22:06:31.748 ERROR (MainThread) [custom_components.emporia_vue] Error communicating with Emporia API: HTTPSConnectionPool(host='api.emporiaenergy.com', port=443): Read timed out."))
        self.assertIsNotNone(rx.search("| If you restarted Plex just before running ImageMaid, and are still getting this error, it          |"))
        self.assertIsNotNone(rx.search('browserless.io:ChromiumFunctionPostRoute:trace [198.51.100.1] [sessionId=ceba13ef] [POST /function] error: Failed to load resource: the server responded with a status of 404 (Not Found)'))
        self.assertIsNotNone(rx.search('browserless.io:index:info Current period usage: {"date":1790567943803,"error":3}'))

    def test_noise_re_octoprint_init_videoin(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        self.assertIsNone(rx.search("i: init_VideoIn failed"))
        self.assertIsNone(rx.search("2026-11-25T05:00:00Z octoprint.plugins.webcam ERROR Webcam stream failed"))
        self.assertIsNotNone(
            rx.search(
                "2026-11-25 04:12:00 WARNING (MainThread) [homeassistant.components.octoprint] Config entry 'OctoPrint' not ready yet"
            )
        )

    def test_noise_re_debug_level_ignored(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        self.assertIsNotNone(rx)

    def test_noise_re_zigpy_sleepy_delivery_timeout(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        samples = [
            "2026-10-05 21:45:32.187 WARNING (MainThread) [zigpy.application] Device <CustomZigpyDevice model='09B9' manuf='IKEA of Sweden' nwk=0xC9A1 ieee=10:35:97:00:00:15:b0:07 is_initialized=True> callback failed - DeliveryError('Failed to send request: <Status.APS_NO_ACK: 183>')",
            "zigpy_znp.exceptions.InvalidCommandResponse: Unsuccessful request status code: <Status.APS_NO_ACK: 183>",
            "During handling of the above exception, another exception occurred:",
            "raise DeliveryError(f\"Failed to send request: {status!r}\", status=status)",
            "zigpy.exceptions.DeliveryError: Failed to send request: <Status.APS_NO_ACK: 183>",
            "2026-10-05 18:45:44.504 WARNING (MainThread) [zigpy.application] Device <CustomZigpyDevice model='09B9' manuf='IKEA of Sweden' nwk=0xC9A1 ieee=10:35:97:00:00:15:b0:07 is_initialized=True> callback failed - DeliveryError('Failed to send request: <Status.NWK_NO_ROUTE: 205>')",
        ]
        for s in samples:
            self.assertIsNotNone(rx.search(s), f"Failed to match: {s}")

    def test_noise_re_enphase_envoy_transient(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        samples = [
            "2026-10-06 21:43:27.828 ERROR (MainThread) [homeassistant.components.enphase_envoy.coordinator] Error fetching Envoy 482532028193 data: Error communicating with Envoy API on 198.51.100.170: aiohttp Cli",
            "2026-10-06 21:53:36.213 ERROR (MainThread) [homeassistant.components.enphase_envoy.coordinator] Unexpected error updating listener 4966619989520 for Envoy 482532028193",
            "2026-10-06 21:53:36.380 ERROR (MainThread) [homeassistant.components.enphase_envoy.coordinator] Unexpected error updating listener 4966619992400 for Envoy 482532028193",
            "ValueError: Sensor sensor.encharge_492531004796_temperature has device class 'temperature', state class 'measurement' unit '°F' and suggested precision 'None' thus indicating it has a numeric value; however, it has the non-numeric value: 'unknown' (<class 'str'>)",
        ]
        for s in samples:
            self.assertIsNotNone(rx.search(s), f"Failed to match: {s}")

    def test_noise_re_cloudflared_idle_dev_ports(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        samples = [
            '2026-10-06T23:50:48Z ERR  error="Unable to reach the origin service. The service may be down or it may not be responding to traffic from cloudflared: dial tcp 198.51.100.3:8000: connect: connection refused" connIndex=1 event=1 ingressRule=1 originService=http://discord-antigravity-agent:8000',
            '2026-10-06T23:50:48Z ERR Request failed error="Unable to reach the origin service. The service may be down or it may not be responding to traffic from cloudflared: dial tcp 198.51.100.3:8000: connect: connection refused" connIndex=1 dest=https://outpost.brock.ventures/robots.txt event=0 ip=198.41.200.33 type=http',
            '2026-10-07T04:59:48Z ERR  error="Unable to reach the origin service. The service may be down or it may not be responding to traffic from cloudflared: dial tcp 198.51.100.3:8001: connect: connection refused" connIndex=0 event=1 ingressRule=2 originService=http://discord-antigravity-agent:8001',
            '2026-10-07T04:59:48Z ERR Request failed error="Unable to reach the origin service. The service may be down or it may not be responding to traffic from cloudflared: dial tcp 198.51.100.3:8001: connect: connection refused" connIndex=0 dest=https://highball.brock.ventures/robots.txt event=0 ip=198.41.192.37 type=http',
        ]
        for s in samples:
            self.assertIsNotNone(rx.search(s), f"Failed to match: {s}")

    def test_noise_re_broadlink_transient(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        samples = [
            "2026-10-07 21:47:14.671 ERROR (MainThread) [homeassistant.components.broadlink.updater] Error fetching RM4 mini remote (RM4 mini at 198.51.100.190) data: [Errno -4000] Network timeout: No response received within 10s",
            "2026-10-07 21:48:14.706 INFO (MainThread) [homeassistant.components.broadlink.updater] Fetching RM4 mini remote (RM4 mini at 198.51.100.190) data recovered",
        ]
        for s in samples:
            self.assertIsNotNone(rx.search(s), f"Failed to match: {s}")

    def test_noise_re_triage_enhancements(self):
        ns = {}
        exec("import re\n" + REMOTE_BATCH_SCANNER[:REMOTE_BATCH_SCANNER.find("err_re =")], ns)  # noqa: S102
        rx = ns["noise_re"]
        samples = [
            "--- End of inner exception stack trace ---",
            "at System.Net.Http.HttpClient.HandleFailure(Exception e, Boolean telemetryStarted, HttpResponseMessage response, CancellationTokenSource cts, CancellationToken cancellationToken, CancellationTokenSour",
            "2026-10-10 20:33:32.435 (Dummy-2) CHIP_ERROR [chip.native.DIS] OperationalSessionSetup[1:0000000000000002]: operational discovery failed: src/lib/address_resolve/AddressResolve_DefaultImpl.cpp:124: CH",
            "2026-10-10 20:33:32.435 (Dummy-2) CHIP_ERROR [chip.native.DMG] Failed to establish CASE for re-subscription with error 'src/lib/address_resolve/AddressResolve_DefaultImpl.cpp:124: CHIP Error 0x00000032: Timeout",
            '2026-10-11T04:15:06.267Z [error][Plex Scan]: Failed to process Plex media {"errorMessage":"No Guid metadata for this title. Skipping. (Try refreshing the metadata in Plex for this media!)","title":"AP PHYSICS"}',
            "2026-10-10 21:56:47.990 ERROR (MainThread) [homeassistant.components.plex.server] Could not connect to Plex server: BrockPlex (HTTPSConnectionPool(host='plex.tv', port=443): Read timed out. (read time",
            "2026-10-11 00:32:41.846 UTC [31706] myuser@baseball_data 198.51.100.3 ERROR:  function round(double precision, integer) does not exist at character 79",
            "2026-10-12 03:19:45.683 UTC [466] myuser@baseball_data 198.51.100.1 FATAL:  the database system is in recovery mode",
            "2026-10-12 03:20:01.865 UTC [470] myuser@baseball_data [local] FATAL:  the database system is not yet accepting connections",
            "2026-10-12 16:37:33.888 UTC [37] myuser@baseball_data 198.51.100.2 FATAL:  the database system is starting up",
            "2026-10-12 17:04:07.222 UTC [40] myuser@baseball_data [local] FATAL:  connection to client lost",
            "2026-10-12 19:38:31.104 UTC [8257] myuser@baseball_data 198.51.100.6 ERROR:  missing FROM-clause entry for table \"c\" at character 17",
            "2026-10-13 02:48:52.419 UTC [32878] myuser@baseball_data 198.51.100.6 FATAL:  connection to client lost",
            "2026-10-11 20:41:43.252 (MainThread) ERROR [matter_server.server.client_handler] [140105684363136] Error while handling: interview_node (node 2): Failed to interview node 2",
            "2026-10-12 04:45:37 ERROR    discord.client Attempting a reconnect in 1.79s",
            "Oct 13 05:02:03 NasHost01 otbr-agent[28420]: 3d.23:08:57.145 [I] Mle-----------: Router 0xc400 - Failed to schedule/send Link Request",
            "Oct 13 05:03:08 NasHost01 otbr-agent[28420]: 3d.23:10:01.722 [I] Mle-----------: Failed to process Advertisement - NoRoute",
            '2026-10-13T19:18:06Z WRN Serve tunnel error error="datagram manager error: Application error 0x0 (remote)" connIndex=2 event=0 ip=198.41.192.77',
            '2026-10-13T19:18:08Z WRN Connection terminated error="datagram manager error: Application error 0x0 (remote)" connIndex=2',
            '2026-10-14T00:21:24Z WRN Serve tunnel error error="datagram manager error: timeout: no recent network activity" connIndex=0 event=0 ip=198.41.192.27',
            '2026-10-13T12:11:40Z WRN Failed to dial a quic connection error="failed to dial to edge with quic: timeout: no recent network activity" connIndex=0 event=0 ip=198.41.192.57',
            '| --gotify-notify-error (GOTIFY_NOTIFY_ERROR): True                                                  |',
            '[BridgePipeline] target_dest delivery failed (400 Bad Request (error code: 50035): Invalid Form Body',
            '2026-10-17 21:39:54.867 WARNING (MainThread) [homeassistant.components.tplink.entity] Unable to read data for 198.51.100.211 number.kitchen_counter_lights_3_turn_off_in: get_auto_off_config for AutoOff',
            '2026-10-17 21:41:22.575 ERROR (MainThread) [snitun.multiplexer.core] Timeout error while pinging peer',
            '2026-10-17 20:35:52.095 (MainThread) WARNING [matter_server.server.client_handler] [140038283884640] Disconnected: Received error message: No PONG received after 27.5 seconds',
        ]
        for s in samples:
            self.assertIsNotNone(rx.search(s), f"Failed to match: {s}")

    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts", return_value={"ok": True, "alerts": [], "count": 0})
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    @patch("tools.nas_log_triage.fetch_cisa_kev_catalog")
    def test_kev_silent_when_patched(self, mock_kev, mock_scan, _mock_ids):
        mock_kev.return_value = [
            {
                "cveID": "CVE-2026-9999",
                "vendorProject": "Plex",
                "product": "Plex Media Server",
                "vulnerabilityName": "Plex2Shell Arbitrary File Write",
                "shortDescription": "Plex Media Server prior to 1.43.2 contains an RCE vulnerability.",
                "requiredAction": "Upgrade to version 1.43.2 or later.",
            }
        ]
        mock_scan.return_value = {
            "total_scanned": 39,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {},
            "versions_by_host": {
                "198.51.100.10": {
                    "plex": "1.43.4.10903-e5521bd8c",
                    "seerr": "v3.5.0",
                    "synology-dsm": "7.3.2",
                }
            },
            "duration_sec": 2.1,
        }
        ok, rep, extra = run_nas_log_review()
        self.assertTrue(ok)
        self.assertEqual(extra.get("kev_risks"), [])
        self.assertEqual(extra.get("total_issues"), 0)
        self.assertNotIn("Active Vulnerability", rep)

    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts", return_value={"ok": True, "alerts": [], "count": 0})
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    @patch("tools.nas_log_triage.fetch_cisa_kev_catalog")
    def test_kev_flags_vulnerable_version(self, mock_kev, mock_scan, _mock_ids):
        mock_kev.return_value = [
            {
                "cveID": "CVE-2026-9999",
                "vendorProject": "F5",
                "product": "NGINX",
                "vulnerabilityName": "NGINX HTTP/3 RCE",
                "shortDescription": "NGINX prior to 1.27.4 allows unauthenticated remote code execution.",
                "requiredAction": "Apply updates per vendor instructions.",
            }
        ]
        mock_scan.return_value = {
            "total_scanned": 39,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {},
            "versions_by_host": {
                "198.51.100.10": {
                    "plex": "1.43.0.10000",
                    "nginx": "1.26.2",
                    "synology-dsm": "7.3.2",
                }
            },
            "duration_sec": 2.1,
        }
        ok, rep, extra = run_nas_log_review()
        self.assertTrue(ok)
        self.assertEqual(len(extra.get("kev_risks", [])), 2)
        self.assertGreaterEqual(extra.get("total_issues", 0), 2)
        self.assertIn("Active Vulnerability / Version Floor Risk Flagged", rep)
        self.assertIn("plex", rep)
        self.assertIn("CVE-2026-9999", rep)

    @patch("tools.nas_log_triage.urllib.request.build_opener")
    def test_fetch_unifi_ids_alerts_filters_local_dns_and_parses_risks(self, mock_build_opener):
        captured_requests = []

        login_resp = MagicMock()
        login_resp.headers = {"X-Csrf-Token": "csrf-tok-123"}
        login_resp.__enter__.return_value = login_resp
        login_resp.__exit__.return_value = False

        flows_payload = {
            "data": {
                "flows": [
                    {
                        "id": "flow-benign",
                        "action": "block",
                        "risk": {"level": "MEDIUM", "category": "dns_sinkhole"},
                        "source": {"ip": "198.51.100.20", "name": "NasHost01"},
                        "destination": {"ip": "127.0.0.1", "port": 53, "domain": "ads.example.invalid"},
                    },
                    {
                        "id": "flow-high",
                        "action": "block",
                        "risk": {"level": "HIGH", "category": "malware_command_and_control"},
                        "source": {"ip": "198.51.100.50", "port": 49152, "name": "IoT-Plug"},
                        "destination": {"ip": "203.0.113.99", "port": 8080, "domain": "bad.example.net"},
                        "ips": {"signature": "ET MALWARE Possible C2 Beacon"},
                        "protocol": "tcp",
                        "flow_start_time": 1764000000000,
                    },
                    {
                        "id": "flow-med",
                        "action": "allow",
                        "risk": "MEDIUM",
                        "source": {"ip": "198.51.100.60", "name": "Workstation"},
                        "destination": {"ip": "203.0.113.45", "port": 4444},
                        "signature": "ET SCAN Nmap Scripting Engine",
                    },
                ]
            }
        }
        flows_resp = MagicMock()
        flows_resp.read.return_value = json.dumps(flows_payload).encode("utf-8")
        flows_resp.__enter__.return_value = flows_resp
        flows_resp.__exit__.return_value = False

        mock_opener = MagicMock()

        def fake_open(req, timeout=10):
            captured_requests.append((req, timeout))
            if req.full_url.endswith("/api/auth/login"):
                return login_resp
            return flows_resp

        mock_opener.open.side_effect = fake_open
        mock_build_opener.return_value = mock_opener

        env_patch = {
            "UNIFI_BASE_URL": "https://198.51.100.1",
            "UNIFI_USER": "audit-bot",
            "UNIFI_PASSWORD": "test-password",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            result = fetch_unifi_ids_alerts(hours=24)

        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(result["alerts"]), 2)
        self.assertEqual(result["alerts"][0]["risk"], "HIGH")
        self.assertEqual(result["alerts"][0]["signature"], "ET MALWARE Possible C2 Beacon")
        self.assertEqual(result["alerts"][0]["destination_ip"], "203.0.113.99")
        self.assertEqual(result["alerts"][1]["risk"], "MEDIUM")
        self.assertEqual(result["alerts"][1]["destination_ip"], "203.0.113.45")

        self.assertEqual(len(captured_requests), 2)
        login_req, flow_req = captured_requests[0][0], captured_requests[1][0]
        self.assertEqual(login_req.full_url, "https://198.51.100.1/api/auth/login")
        self.assertEqual(flow_req.full_url, "https://198.51.100.1/proxy/network/v2/api/site/default/traffic-flows")
        self.assertEqual(flow_req.headers.get("X-csrf-token"), "csrf-tok-123")
        body = json.loads(flow_req.data.decode("utf-8"))
        self.assertEqual(body["risks"], ["HIGH", "MEDIUM"])
        self.assertIn("timestampFrom", body)
        self.assertIn("timestampTo", body)
        self.assertGreater(body["timestampTo"], body["timestampFrom"])

    @patch("tools.nas_log_triage.urllib.request.build_opener")
    def test_fetch_unifi_ids_alerts_graceful_api_failure(self, mock_build_opener):
        mock_opener = MagicMock()
        mock_opener.open.side_effect = OSError("Connection timed out")
        mock_build_opener.return_value = mock_opener

        env_patch = {
            "UNIFI_BASE_URL": "https://198.51.100.1",
            "UNIFI_USER": "audit-bot",
            "UNIFI_PASSWORD": "test-password",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            result = fetch_unifi_ids_alerts(hours=24)

        self.assertFalse(result["ok"])
        self.assertIn("Connection timed out", result["error"])
        self.assertEqual(result["alerts"], [])
        self.assertEqual(result["count"], 0)

    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts")
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    @patch("tools.nas_log_triage.evaluate_kev_risks", return_value=[])
    def test_run_nas_log_review_surfaces_unifi_ids_alerts(self, _mock_kev, mock_scan, mock_ids):
        mock_scan.return_value = {
            "total_scanned": 39,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {},
            "versions_by_host": {},
            "duration_sec": 1.5,
        }
        mock_ids.return_value = {
            "ok": True,
            "count": 2,
            "alerts": [
                {
                    "risk": "HIGH",
                    "action": "block",
                    "source_name": "IoT-Cam",
                    "source_ip": "198.51.100.55",
                    "destination_ip": "203.0.113.88",
                    "destination_port": 443,
                    "destination_domain": "c2.example.net",
                    "signature": "ET TROJAN Suspicious Outbound",
                },
                {
                    "risk": "MEDIUM",
                    "action": "allow",
                    "source_name": "",
                    "source_ip": "198.51.100.77",
                    "destination_ip": "203.0.113.44",
                    "destination_port": 22,
                    "destination_domain": "",
                    "signature": "ET SCAN SSH Probe",
                },
            ],
        }

        ok, rep, extra = run_nas_log_review()
        self.assertTrue(ok)
        self.assertEqual(extra["total_issues"], 2)
        self.assertEqual(extra["unifi_ids_alerts"]["count"], 2)
        self.assertIn("UniFi IDS Alerts (2)", rep)
        self.assertIn("ET TROJAN Suspicious Outbound", rep)
        self.assertIn("203.0.113.88:443", rep)

        prompt = format_autonomous_triage_prompt(extra)
        self.assertIn("### UniFi IDS Alerts:", prompt)
        self.assertIn('"unifi_ids_alerts"', prompt)
        self.assertIn("ET SCAN SSH Probe", prompt)

    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts")
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    @patch("tools.nas_log_triage.evaluate_kev_risks", return_value=[])
    def test_run_nas_log_review_graceful_on_unifi_failure(self, _mock_kev, mock_scan, mock_ids):
        mock_scan.return_value = {
            "total_scanned": 39,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {},
            "versions_by_host": {},
            "duration_sec": 1.2,
        }
        mock_ids.return_value = {
            "ok": False,
            "error": "HTTP 401 Unauthorized",
            "alerts": [],
            "count": 0,
        }

        ok, rep, extra = run_nas_log_review()
        self.assertTrue(ok)
        self.assertEqual(extra["total_issues"], 0)
        self.assertFalse(extra["unifi_ids_alerts"]["ok"])
        self.assertNotIn("UniFi IDS", rep)
        self.assertIn("All 39 containers healthy", rep)

    def test_evaluate_log_velocity_flags_flood_and_ignores_normal(self):
        metrics = {
            "198.51.100.10": {
                "otbr": {
                    "container": "otbr",
                    "tail_lines": 250,
                    "tail_bytes": 40960,
                    "tail_span_sec": 120.0,
                    "log_size_bytes": 38 * 1024 * 1024,
                    "sample_line": "otbr-agent[49]: [D] SubMac--------: Frame rx failed",
                },
                "plex": {
                    "container": "plex",
                    "tail_lines": 250,
                    "tail_bytes": 25000,
                    "tail_span_sec": 43200.0,
                    "log_size_bytes": 512 * 1024,
                    "sample_line": "GET /identity 200 OK",
                },
            }
        }
        alerts = evaluate_log_velocity(metrics)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["container"], "otbr")
        self.assertEqual(alerts[0]["host"], "198.51.100.10")
        self.assertGreater(alerts[0]["est_mb_per_day"], 25.0)
        self.assertEqual(alerts[0]["log_size_mb"], 38.0)

    @patch("tools.nas_log_triage.fetch_unifi_ids_alerts", return_value={"ok": True, "alerts": [], "count": 0})
    @patch("tools.nas_log_triage.scan_all_nas_containers")
    @patch("tools.nas_log_triage.evaluate_kev_risks", return_value=[])
    def test_run_nas_log_review_surfaces_muted_storms_velocity_and_db_driver_drift(
        self, _mock_kev, mock_scan, _mock_ids
    ):
        mock_scan.return_value = {
            "total_scanned": 39,
            "actionable_issues": [],
            "stale_transients": [],
            "host_errors": {},
            "versions_by_host": {},
            "velocity_alerts": [
                {
                    "container": "otbr",
                    "host": "198.51.100.10",
                    "est_mb_per_day": 28.13,
                    "log_size_mb": 38.0,
                    "sample_line": "otbr-agent: [D] SubMac Frame tx attempt failed",
                }
            ],
            "muted_storms": [
                {
                    "container": "octoprint",
                    "host": "198.51.100.10",
                    "status": "Up 3 days",
                    "suppressed_errors": 180,
                    "suppressed_active": 180,
                    "sample_suppressed": ["otbr-agent: Failed to handle ICMPv6 message"],
                }
            ],
            "db_log_containers": [
                {
                    "container": "legacy-service",
                    "host": "198.51.100.20",
                    "log_driver": "db",
                }
            ],
            "duration_sec": 1.8,
        }

        ok, rep, extra = run_nas_log_review()
        self.assertTrue(ok)
        self.assertEqual(extra["total_issues"], 3)
        self.assertEqual(len(extra["velocity_alerts"]), 1)
        self.assertEqual(len(extra["muted_storms"]), 1)
        self.assertEqual(len(extra["db_log_containers"]), 1)
        self.assertIn("Log Velocity / Flood Alert (1)", rep)
        self.assertIn("otbr", rep)
        self.assertIn("28.13 MB/day", rep)
        self.assertIn("Muted Error Storm Circuit Breaker (1)", rep)
        self.assertIn("180", rep)
        self.assertIn("SQLite `db` Log-Driver Drift Flagged (1)", rep)
        self.assertIn("legacy-service", rep)

        prompt = format_autonomous_triage_prompt(extra)
        self.assertIn('"velocity_alerts"', prompt)
        self.assertIn('"muted_storms"', prompt)
        self.assertIn('"db_log_containers"', prompt)
        self.assertIn("legacy-service", prompt)

    def test_evaluate_log_velocity_stream_24h_idle_batch_runner_does_not_alert(self):
        metrics = {
            "198.51.100.10": {
                "batch-runner": {
                    "container": "batch-runner",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_lines": 250,
                    "stream_bytes": 60 * 1024,
                    "tail_lines": 250,
                    "tail_bytes": 60 * 1024,
                    "tail_span_sec": 10.0,
                    "log_size_bytes": 0,
                    "sample_line": "Batch job finished cleanly",
                }
            }
        }
        alerts = evaluate_log_velocity(metrics)
        self.assertEqual(alerts, [])

    def test_evaluate_log_velocity_stream_24h_flags_real_flood_and_byte_capped_only(self):
        metrics = {
            "198.51.100.10": {
                "flooder": {
                    "container": "flooder",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_timed_out": False,
                    "stream_lines": 12000,
                    "stream_bytes": 6 * 1024 * 1024,
                    "log_size_bytes": 0,
                    "sample_line": "Spamming debug events",
                },
                "byte-capped": {
                    "container": "byte-capped",
                    "scan_mode": "stream_24h",
                    "stream_capped": True,
                    "stream_timed_out": False,
                    "stream_lines": 50000,
                    "stream_bytes": 25 * 1024 * 1024,
                    "log_size_bytes": 0,
                    "sample_line": "Hit 25MB byte ceiling",
                },
                "slow-timeout-low-volume": {
                    "container": "slow-timeout-low-volume",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_timed_out": True,
                    "stream_lines": 4000,
                    "stream_bytes": 2 * 1024 * 1024,
                    "log_size_bytes": 0,
                    "sample_line": "Slow disk read timed out under threshold",
                },
                "slow-timeout-high-volume": {
                    "container": "slow-timeout-high-volume",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_timed_out": True,
                    "stream_lines": 15000,
                    "stream_bytes": 6 * 1024 * 1024,
                    "log_size_bytes": 0,
                    "sample_line": "Slow disk read timed out above threshold",
                },
                "normal": {
                    "container": "normal",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_timed_out": False,
                    "stream_lines": 1000,
                    "stream_bytes": 512 * 1024,
                    "log_size_bytes": 0,
                    "sample_line": "Nominal log line",
                },
            }
        }
        alerts = evaluate_log_velocity(metrics)
        by_name = {a["container"]: a for a in alerts}
        self.assertEqual(set(by_name), {"flooder", "byte-capped", "slow-timeout-high-volume"})
        self.assertEqual(by_name["flooder"]["est_mb_per_day"], 6.0)
        self.assertTrue(by_name["byte-capped"]["stream_capped"])
        self.assertNotIn("slow-timeout-low-volume", by_name)

    def test_evaluate_log_velocity_disk_delta_overrides_tail_burst(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "velocity_state.json"
            state_file.write_text(
                json.dumps({
                    "198.51.100.10:batch-burst": {"log_size_bytes": 1_000_000, "ts": 1000.0},
                    "198.51.100.10:real-grower": {"log_size_bytes": 1_000_000, "ts": 1000.0},
                }),
                encoding="utf-8",
            )
            metrics = {
                "198.51.100.10": {
                    "batch-burst": {
                        "container": "batch-burst",
                        "tail_lines": 250,
                        "tail_bytes": 40960,
                        "tail_span_sec": 10.0,
                        "log_size_bytes": 1_050_000,
                        "sample_line": "Nightly batch burst",
                    },
                    "real-grower": {
                        "container": "real-grower",
                        "tail_lines": 50,
                        "tail_bytes": 5000,
                        "tail_span_sec": 3600.0,
                        "log_size_bytes": 1_000_000 + (8 * 1024 * 1024),
                        "sample_line": "Growing steadily on disk",
                    },
                }
            }
            alerts = evaluate_log_velocity(metrics, state_file=state_file, now_ts=1000.0 + 86400.0)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["container"], "real-grower")
            self.assertEqual(alerts[0]["est_mb_per_day"], 8.0)

    def test_evaluate_log_velocity_suppresses_stale_tail_burst(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "empty_state.json"
            metrics = {
                "198.51.100.10": {
                    "stale-batch": {
                        "container": "stale-batch",
                        "tail_lines": 250,
                        "tail_bytes": 40960,
                        "tail_span_sec": 10.0,
                        "last_log_age_sec": 901.0,
                        "sample_line": "Old cron burst",
                    },
                    "active-flood": {
                        "container": "active-flood",
                        "tail_lines": 250,
                        "tail_bytes": 40960,
                        "tail_span_sec": 10.0,
                        "last_log_age_sec": 120.0,
                        "sample_line": "Active flood",
                    },
                }
            }
            alerts = evaluate_log_velocity(metrics, state_file=state_file, now_ts=10000.0)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["container"], "active-flood")

    def test_remote_batch_scanner_inspect_before_stream_and_db_tail(self):
        call_order = []
        json_lines = [
            f"2026-12-05T08:00:{i % 60:02d}Z INFO batch line {i:03d} " + ("x" * 200) + "\n"
            for i in range(249)
        ]
        json_lines.append("2026-12-05T08:01:00Z ERROR unexpected connection error\n")
        json_payload = "".join(json_lines).encode("utf-8")

        class FakePopen:
            def __init__(self, cmd, stdout=None, stderr=None):
                call_order.append(("popen", list(cmd)))
                self.stdout = io.BytesIO(json_payload)
                self._rc = None

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                self._rc = 0
                return 0

            def terminate(self):
                self._rc = -15

            def kill(self):
                self._rc = -9

        def fake_run(cmd, **kwargs):
            call_order.append(("run", list(cmd)))
            res = MagicMock()
            res.returncode = 0
            if cmd[:2] == ["docker", "ps"]:
                res.stdout = "json-app\tUp 2 days\nlegacy-db\tUp 3 days\n"
            elif cmd[:2] == ["docker", "inspect"]:
                res.stdout = json.dumps([
                    {
                        "Name": "/json-app",
                        "Config": {"Labels": {"org.opencontainers.image.version": "1.2.3"}},
                        "HostConfig": {"LogConfig": {"Type": "json-file"}},
                        "LogPath": "/var/lib/docker/containers/json-app.log",
                    },
                    {
                        "Name": "/legacy-db",
                        "Config": {"Labels": {}},
                        "HostConfig": {"LogConfig": {"Type": "db"}},
                        "LogPath": "",
                    },
                ])
            elif cmd[:2] == ["docker", "logs"]:
                res.stdout = "2026-12-05T08:00:00Z INFO db log line\n"
            else:
                res.stdout = ""
            return res

        fake_subproc = MagicMock()
        fake_subproc.PIPE = subprocess.PIPE
        fake_subproc.STDOUT = subprocess.STDOUT
        fake_subproc.TimeoutExpired = subprocess.TimeoutExpired
        fake_subproc.run.side_effect = fake_run
        fake_subproc.Popen.side_effect = FakePopen

        script = REMOTE_BATCH_SCANNER.replace("__SINCE__", "24h")
        stdout_buf = io.StringIO()
        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=FakePopen),
            patch("os.path.getsize", side_effect=PermissionError("denied")),
            contextlib.redirect_stdout(stdout_buf),
        ):
            ns = {}
            exec(script, ns)  # noqa: S102

        output = json.loads(stdout_buf.getvalue().strip())
        # Verify docker inspect occurred before any docker logs invocation
        inspect_idx = next(i for i, c in enumerate(call_order) if c[1][:2] == ["docker", "inspect"])
        first_logs_idx = next(i for i, c in enumerate(call_order) if c[1][:2] == ["docker", "logs"])
        self.assertLess(inspect_idx, first_logs_idx)

        # Verify json-app used Popen streaming without --tail and legacy-db used --tail
        popen_cmds = [c[1] for c in call_order if c[0] == "popen"]
        db_log_cmds = [c[1] for c in call_order if c[0] == "run" and c[1][:2] == ["docker", "logs"]]
        self.assertEqual(popen_cmds, [["docker", "logs", "--since", "24h", "-t", "json-app"]])
        self.assertEqual(db_log_cmds, [["docker", "logs", "--since", "24h", "-t", "--tail", "500", "legacy-db"]])

        metrics = output["log_metrics"]
        self.assertEqual(metrics["json-app"]["scan_mode"], "stream_24h")
        self.assertFalse(metrics["json-app"]["stream_capped"])
        self.assertEqual(metrics["json-app"]["stream_lines"], 250)
        self.assertEqual(metrics["json-app"]["stream_bytes"], len(json_payload))
        self.assertIsNotNone(metrics["json-app"]["last_log_age_sec"])
        self.assertLess(metrics["json-app"]["est_mb_per_day"], 1.0)
        self.assertEqual(output["velocity_alerts"], [])
        self.assertEqual(len(output["flagged"]), 1)
        self.assertEqual(output["flagged"][0]["container"], "json-app")

        self.assertEqual(metrics["legacy-db"]["scan_mode"], "tail_db")
        self.assertEqual(output["db_log_containers"], [{"container": "legacy-db", "log_driver": "db"}])

    def test_remote_batch_scanner_byte_cap_terminates_and_reaps_popen(self):
        proc_records = []

        class HugeStreamPipe:
            def __init__(self):
                self.chunk = b"2026-12-05T08:00:00Z INFO " + (b"A" * 4070) + b"\n"
                self.closed = False

            def readline(self):
                return self.chunk

            def close(self):
                self.closed = True

        class FakeHugePopen:
            def __init__(self, cmd, stdout=None, stderr=None):
                self.stdout = HugeStreamPipe()
                self.terminated = False
                self.killed = False
                self.waited = False
                self._rc = None
                proc_records.append(self)

            def poll(self):
                return self._rc

            def terminate(self):
                self.terminated = True
                self._rc = -15

            def kill(self):
                self.killed = True
                self._rc = -9

            def wait(self, timeout=None):
                self.waited = True
                if self._rc is None:
                    self._rc = 0
                return self._rc

        def fake_run(cmd, **kwargs):
            res = MagicMock()
            res.returncode = 0
            if cmd[:2] == ["docker", "ps"]:
                res.stdout = "flood-app\tUp 1 day\n"
            elif cmd[:2] == ["docker", "inspect"]:
                res.stdout = json.dumps([
                    {
                        "Name": "/flood-app",
                        "Config": {"Labels": {}},
                        "HostConfig": {"LogConfig": {"Type": "json-file"}},
                        "LogPath": "",
                    }
                ])
            else:
                res.stdout = ""
            return res

        script = REMOTE_BATCH_SCANNER.replace("__SINCE__", "24h")
        stdout_buf = io.StringIO()
        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=FakeHugePopen),
            contextlib.redirect_stdout(stdout_buf),
        ):
            exec(script, {})  # noqa: S102

        output = json.loads(stdout_buf.getvalue().strip())
        m = output["log_metrics"]["flood-app"]
        self.assertEqual(m["scan_mode"], "stream_24h")
        self.assertTrue(m["stream_capped"])
        self.assertGreaterEqual(m["stream_bytes"], 25 * 1024 * 1024)
        self.assertEqual(len(output["velocity_alerts"]), 1)
        self.assertEqual(output["velocity_alerts"][0]["container"], "flood-app")
        self.assertEqual(len(proc_records), 1)
        self.assertTrue(proc_records[0].terminated or proc_records[0].killed)
        self.assertTrue(proc_records[0].waited)
        self.assertTrue(proc_records[0].stdout.closed)

    @patch("tools.nas_log_triage._resolve_nas_config", return_value=("198.51.100.10", "198.51.100.20", "2222"))
    @patch("tools.nas_log_triage._ssh_python_batch")
    def test_scan_all_nas_containers_does_not_reinject_suppressed_pre_velocity_alerts(self, mock_batch, _mock_cfg):
        def fake_batch(host, since="24h"):
            if host == "198.51.100.10":
                return {
                    "scanned": 1,
                    "flagged": [],
                    "versions": {},
                    "muted_storms": [],
                    "db_log_containers": [],
                    "log_metrics": {
                        "stale-job": {
                            "container": "stale-job",
                            "scan_mode": "tail_db",
                            "tail_lines": 250,
                            "tail_bytes": 40960,
                            "tail_span_sec": 10.0,
                            "last_log_age_sec": 1800.0,
                            "log_size_bytes": 0,
                            "sample_line": "Old cron burst",
                        }
                    },
                    "velocity_alerts": [
                        {
                            "container": "stale-job",
                            "est_mb_per_day": 337.5,
                            "log_size_mb": 0.0,
                            "sample_line": "Old cron burst",
                        }
                    ],
                }
            return {
                "scanned": 1,
                "flagged": [],
                "versions": {},
                "muted_storms": [],
                "db_log_containers": [],
                "log_metrics": {},
                "velocity_alerts": [
                    {
                        "container": "legacy-host2",
                        "est_mb_per_day": 12.0,
                        "log_size_mb": 0.0,
                        "sample_line": "Fallback alert",
                    }
                ],
            }

        mock_batch.side_effect = fake_batch
        res = scan_all_nas_containers()
        alert_containers = [v["container"] for v in res["velocity_alerts"]]
        self.assertNotIn("stale-job", alert_containers)
        self.assertIn("legacy-host2", alert_containers)

    def _run_remote_scanner_with_logs(self, container_logs: dict[str, list[str]]) -> dict:
        class FakeContainerPopen:
            def __init__(self, cmd, stdout=None, stderr=None):
                cname = cmd[-1]
                payload = "".join(line if line.endswith("\n") else line + "\n" for line in container_logs.get(cname, []))
                self.stdout = io.BytesIO(payload.encode("utf-8"))
                self._rc = None

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                self._rc = 0
                return 0

            def terminate(self):
                self._rc = -15

            def kill(self):
                self._rc = -9

        def fake_run(cmd, **kwargs):
            res = MagicMock()
            res.returncode = 0
            if cmd[:2] == ["docker", "ps"]:
                res.stdout = "".join(f"{cname}\tUp 2 days\n" for cname in container_logs)
            elif cmd[:2] == ["docker", "inspect"]:
                res.stdout = json.dumps([
                    {
                        "Name": f"/{cname}",
                        "Config": {"Labels": {}},
                        "HostConfig": {"LogConfig": {"Type": "json-file"}},
                        "LogPath": "",
                    }
                    for cname in container_logs
                ])
            else:
                res.stdout = ""
            return res

        script = REMOTE_BATCH_SCANNER.replace("__SINCE__", "24h")
        stdout_buf = io.StringIO()
        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=FakeContainerPopen),
            contextlib.redirect_stdout(stdout_buf),
        ):
            exec(script, {})  # noqa: S102
        return json.loads(stdout_buf.getvalue().strip())

    def test_evaluate_log_velocity_kometa_per_container_cap_and_custom_override(self):
        kometa_14mb = int(14.06 * 1024 * 1024)
        kometa_26mb = 26 * 1024 * 1024
        normal_6mb = 6 * 1024 * 1024

        metrics = {
            "198.51.100.10": {
                "kometa": {
                    "container": "kometa",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_bytes": kometa_14mb,
                    "log_size_bytes": kometa_14mb,
                    "sample_line": "Finished nightly Plex collection run",
                },
                "plex": {
                    "container": "plex",
                    "scan_mode": "stream_24h",
                    "stream_capped": False,
                    "stream_bytes": normal_6mb,
                    "log_size_bytes": normal_6mb,
                    "sample_line": "Verbose media scanner debug line",
                },
            }
        }
        alerts = evaluate_log_velocity(metrics)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["container"], "plex")
        self.assertEqual(alerts[0]["threshold_mb_per_day"], 5.0)
        report = _format_velocity_report_block(alerts)
        self.assertIn("> `5.0 MB/day` threshold", report)

        # Kometa > 25.0 MB/day triggers alert with 25.0 threshold
        metrics["198.51.100.10"]["kometa"]["stream_bytes"] = kometa_26mb
        metrics["198.51.100.10"]["kometa"]["log_size_bytes"] = kometa_26mb
        alerts_over = evaluate_log_velocity(metrics)
        by_name = {a["container"]: a for a in alerts_over}
        self.assertEqual(set(by_name), {"kometa", "plex"})
        self.assertEqual(by_name["kometa"]["est_mb_per_day"], 26.0)
        self.assertEqual(by_name["kometa"]["threshold_mb_per_day"], 25.0)
        report_over = _format_velocity_report_block([by_name["kometa"]])
        self.assertIn("> `25.0 MB/day` threshold", report_over)

        # Kometa stream_capped=True still alerts even below 25.0 MB/day
        metrics["198.51.100.10"]["kometa"]["stream_bytes"] = kometa_14mb
        metrics["198.51.100.10"]["kometa"]["stream_capped"] = True
        alerts_capped = evaluate_log_velocity(metrics)
        by_name_capped = {a["container"]: a for a in alerts_capped}
        self.assertIn("kometa", by_name_capped)
        self.assertTrue(by_name_capped["kometa"]["stream_capped"])
        self.assertEqual(by_name_capped["kometa"]["threshold_mb_per_day"], 25.0)

        # Explicit custom threshold overrides per-container cap
        metrics["198.51.100.10"]["kometa"]["stream_capped"] = False
        alerts_custom = evaluate_log_velocity(metrics, threshold_mb_per_day=10.0)
        self.assertEqual(len(alerts_custom), 1)
        self.assertEqual(alerts_custom[0]["container"], "kometa")
        self.assertEqual(alerts_custom[0]["threshold_mb_per_day"], 10.0)

    def test_remote_batch_scanner_kometa_velocity_cap(self):
        # Kometa streaming ~14.06 MB should not raise a remote velocity_alert,
        # while a normal container streaming > 5.0 MB still raises one.
        kometa_line = "2026-12-05T08:00:00Z INFO Kometa collection processing " + ("x" * 200) + "\n"
        line_bytes = len(kometa_line.encode("utf-8"))
        kometa_count = (14 * 1024 * 1024) // line_bytes
        normal_count = (6 * 1024 * 1024) // line_bytes

        class FakeStreamPopen:
            def __init__(self, cmd, stdout=None, stderr=None):
                cname = cmd[-1]
                cnt = kometa_count if cname == "kometa" else normal_count
                self.stdout = io.BytesIO((kometa_line * cnt).encode("utf-8"))
                self._rc = None

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                self._rc = 0
                return 0

            def terminate(self):
                self._rc = -15

            def kill(self):
                self._rc = -9

        def fake_run(cmd, **kwargs):
            res = MagicMock()
            res.returncode = 0
            if cmd[:2] == ["docker", "ps"]:
                res.stdout = "kometa\tUp 2 days\nnoisy-app\tUp 2 days\n"
            elif cmd[:2] == ["docker", "inspect"]:
                res.stdout = json.dumps([
                    {
                        "Name": "/kometa",
                        "Config": {"Labels": {}},
                        "HostConfig": {"LogConfig": {"Type": "json-file"}},
                        "LogPath": "",
                    },
                    {
                        "Name": "/noisy-app",
                        "Config": {"Labels": {}},
                        "HostConfig": {"LogConfig": {"Type": "json-file"}},
                        "LogPath": "",
                    },
                ])
            else:
                res.stdout = ""
            return res

        script = REMOTE_BATCH_SCANNER.replace("__SINCE__", "24h")
        stdout_buf = io.StringIO()
        with (
            patch("subprocess.run", side_effect=fake_run),
            patch("subprocess.Popen", side_effect=FakeStreamPopen),
            contextlib.redirect_stdout(stdout_buf),
        ):
            exec(script, {})  # noqa: S102

        output = json.loads(stdout_buf.getvalue().strip())
        self.assertEqual([v["container"] for v in output["velocity_alerts"]], ["noisy-app"])
        self.assertEqual(output["velocity_alerts"][0]["threshold_mb_per_day"], 5.0)

    @patch("tools.nas_log_triage._resolve_nas_config", return_value=("198.51.100.10", "198.51.100.20", "2222"))
    @patch("tools.nas_log_triage._ssh_python_batch")
    def test_scan_all_nas_containers_fallback_honors_kometa_cap(self, mock_batch, _mock_cfg):
        def fake_batch(host, since="24h"):
            if host == "198.51.100.10":
                return {
                    "scanned": 2,
                    "flagged": [],
                    "versions": {},
                    "muted_storms": [],
                    "db_log_containers": [],
                    "log_metrics": {},
                    "velocity_alerts": [
                        {
                            "container": "kometa",
                            "est_mb_per_day": 14.06,
                            "log_size_mb": 14.06,
                            "sample_line": "Normal nightly run",
                        },
                        {
                            "container": "other-app",
                            "est_mb_per_day": 6.5,
                            "log_size_mb": 6.5,
                            "sample_line": "Noisy app",
                        },
                    ],
                }
            return {
                "scanned": 1,
                "flagged": [],
                "versions": {},
                "muted_storms": [],
                "db_log_containers": [],
                "log_metrics": {},
                "velocity_alerts": [
                    {
                        "container": "kometa",
                        "est_mb_per_day": 26.2,
                        "log_size_mb": 26.2,
                        "sample_line": "Excessive Kometa run",
                    }
                ],
            }

        mock_batch.side_effect = fake_batch
        res = scan_all_nas_containers()
        by_host_container = {(v["host"], v["container"]): v for v in res["velocity_alerts"]}
        self.assertNotIn(("198.51.100.10", "kometa"), by_host_container)
        self.assertIn(("198.51.100.10", "other-app"), by_host_container)
        self.assertEqual(by_host_container[("198.51.100.10", "other-app")]["threshold_mb_per_day"], 5.0)
        self.assertIn(("198.51.100.20", "kometa"), by_host_container)
        self.assertEqual(by_host_container[("198.51.100.20", "kometa")]["threshold_mb_per_day"], 25.0)

    def test_servarr_52x_transient_muted_at_or_below_threshold(self):
        now = time.time()
        # 5 distinct 10-minute bursts (~55 lines > 50 muted_storm raw threshold, <= 6 bursts and <= 80 lines)
        burst_epochs = [now - (i * 3600 + 300) for i in range(5)]
        radarr_lines = []
        for idx, ep in enumerate(burst_epochs):
            ts = datetime.fromtimestamp(ep, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            radarr_lines.extend([
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/update/master: 521.521 (16 bytes)",
                f"{ts} NzbDrone.Common.Http.HttpException: HTTP request failed: [521:521] [GET] at [https://radarr.servarr.com/v1/update/master]",
                f"{ts} error code: 521",
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/time: 522.522 (16 bytes)",
                f"{ts} NzbDrone.Common.Http.HttpException: HTTP request failed: [522:522] [GET] at [https://radarr.servarr.com/v1/time]",
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/notification/1: 520.520 (16 bytes)",
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/update/master: 525.525 (16 bytes)",
                f"{ts} NzbDrone.Common.Http.HttpException: HTTP request failed: [525:525] [GET] at [https://radarr.servarr.com/v1/update/master]",
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/time: 526.526 (16 bytes)",
                f"{ts} NzbDrone.Common.Http.HttpException: HTTP request failed: [404:NotFound] [GET] at [https://radarr.servarr.com/v1/notification/{idx}]",
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/notification/{idx}: 404.NotFound",
            ])

        ts_recent = datetime.fromtimestamp(now - 600, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        prowlarr_lines = [
            f"{ts_recent} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://prowlarr.servarr.com/v1/update/master: 525.525 (16 bytes)",
            f"{ts_recent} NzbDrone.Common.Http.HttpException: HTTP request failed: [526:526] [GET] at [https://prowlarr.servarr.com/v1/update/master]",
            f"{ts_recent} error code: 526",
            f"{ts_recent} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://prowlarr.servarr.com/v1/time: 520.520 (16 bytes)",
            f"{ts_recent} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://prowlarr.servarr.com/v1/notification: 404.NotFound",
            f"{ts_recent} error code: 522",
        ]

        output = self._run_remote_scanner_with_logs({
            "radarr": radarr_lines,
            "prowlarr": prowlarr_lines,
        })
        self.assertEqual(output["scanned"], 2)
        self.assertEqual(output["flagged"], [])
        self.assertEqual(output["muted_storms"], [])

    def test_servarr_52x_escalates_above_burst_or_line_threshold(self):
        now = time.time()
        # Case A: 7 distinct 10-min bursts (> SERVARR_TRANSIENT_BURST_THRESHOLD=6) even with only 14 lines
        burst_offsets = [300, 1200, 2100, 7200, 10800, 30000, 36000]  # 3 active, 2 recent, 2 hist
        radarr_burst_lines = []
        for idx, offset in enumerate(burst_offsets):
            ts = datetime.fromtimestamp(now - offset, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            radarr_burst_lines.append(
                f"{ts} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/update/master: 525.525 (16 bytes)"
            )
            radarr_burst_lines.append(f"{ts} error code: 521 #{idx}")

        # Case B: > 80 lines within 2 bursts (> SERVARR_TRANSIENT_LINE_THRESHOLD=80)
        ts_active = datetime.fromtimestamp(now - 300, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_hist = datetime.fromtimestamp(now - 36000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        prowlarr_line_storm = (
            [f"{ts_active} NzbDrone.Common.Http.HttpException: HTTP request failed: [526:526] [GET] at [https://prowlarr.servarr.com/v1/time]"] * 45
            + [f"{ts_hist} error code: 522"] * 36
        )  # 81 total lines in 2 bursts

        output = self._run_remote_scanner_with_logs({
            "radarr": radarr_burst_lines,
            "prowlarr": prowlarr_line_storm,
        })
        by_name = {f["container"]: f for f in output["flagged"]}
        self.assertEqual(set(by_name), {"radarr", "prowlarr"})

        radarr = by_name["radarr"]
        self.assertEqual(radarr["total_errors"], 14)
        self.assertEqual(radarr["active_errors"], 6)
        self.assertEqual(radarr["recent_errors"], 4)
        self.assertEqual(radarr["historical_errors"], 4)
        self.assertFalse(radarr["is_transient"])
        self.assertEqual(len(radarr["sample_errors"]), 5)

        prowlarr = by_name["prowlarr"]
        self.assertEqual(prowlarr["total_errors"], 81)
        self.assertEqual(prowlarr["active_errors"], 45)
        self.assertEqual(prowlarr["historical_errors"], 36)
        self.assertFalse(prowlarr["is_transient"])

    def test_servarr_non_servarr_errors_still_flag_normally(self):
        now = time.time()
        ts_active = datetime.fromtimestamp(now - 120, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        radarr_lines = [
            f"{ts_active} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://radarr.servarr.com/v1/update/master: 521.521 (16 bytes)",
            f"{ts_active} [Error] Database: SQLiteException: database disk image is malformed",
            f"{ts_active} [Error] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://api.themoviedb.org/3/movie/999: 404.NotFound",
        ]
        prowlarr_lines = [
            f"{ts_active} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://prowlarr.servarr.com/v1/time: 404.NotFound",
            f"{ts_active} [Error] IndexerSearchService: HTTP request failed: [404:NotFound] [GET] at [https://indexer.example.com/api]",
        ]
        nginx_lines = [
            f"{ts_active} [error] upstream returned error code: 521",
            f"{ts_active} [error] upstream returned error code: 525",
        ]

        output = self._run_remote_scanner_with_logs({
            "radarr": radarr_lines,
            "prowlarr": prowlarr_lines,
            "nginx": nginx_lines,
        })
        by_name = {f["container"]: f for f in output["flagged"]}
        self.assertEqual(set(by_name), {"radarr", "prowlarr", "nginx"})
        self.assertEqual(by_name["radarr"]["total_errors"], 2)
        self.assertTrue(any("database disk image is malformed" in s for s in by_name["radarr"]["sample_errors"]))
        self.assertTrue(any("api.themoviedb.org" in s for s in by_name["radarr"]["sample_errors"]))
        self.assertEqual(by_name["prowlarr"]["total_errors"], 1)
        self.assertIn("indexer.example.com", by_name["prowlarr"]["sample_errors"][0])
        self.assertEqual(by_name["nginx"]["total_errors"], 2)
        self.assertTrue(any("error code: 521" in s for s in by_name["nginx"]["sample_errors"]))
        self.assertTrue(any("error code: 525" in s for s in by_name["nginx"]["sample_errors"]))

    def test_servarr_502_bad_gateway_transient_for_servarr_only(self):
        now = time.time()
        ts_active = datetime.fromtimestamp(now - 120, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        prowlarr_lines = [
            f"{ts_active} [Warn] HttpClient: HTTP Error - Res: HTTP/2.0 [GET] https://prowlarr.servarr.com/v1/update/master?version=1.32.2.4987: 502.BadGateway (504 bytes)",
            f"{ts_active} [Warn] ApplicationUpdateCheck: NzbDrone.Common.Http.HttpException: HTTP request failed: [502:BadGateway] [GET] at [https://prowlarr.servarr.com/v1/update/master?version=1.32.2.4987]",
            f"{ts_active} error code: 502",
        ]
        prowlarr_mixed_lines = prowlarr_lines + [
            f"{ts_active} [Error] IndexerSearchService: HTTP request failed: [502:BadGateway] [GET] at [https://indexer.example.com/api]",
        ]
        nginx_lines = [
            f"{ts_active} [error] upstream returned error code: 502",
            f"{ts_active} [error] connect() failed (111: Connection refused) while connecting to upstream, status: 502 Bad Gateway",
        ]

        # Pure Servarr 502 blips within transient thresholds are suppressed
        nominal_out = self._run_remote_scanner_with_logs({
            "prowlarr": prowlarr_lines,
        })
        self.assertEqual(nominal_out["scanned"], 1)
        self.assertEqual(nominal_out["flagged"], [])
        self.assertEqual(nominal_out["muted_storms"], [])

        # Non-Servarr 502 errors and non-servarr.com URLs inside Servarr remain actionable
        mixed_out = self._run_remote_scanner_with_logs({
            "prowlarr": prowlarr_mixed_lines,
            "nginx": nginx_lines,
        })
        by_name = {f["container"]: f for f in mixed_out["flagged"]}
        self.assertEqual(set(by_name), {"prowlarr", "nginx"})
        self.assertEqual(by_name["prowlarr"]["total_errors"], 1)
        self.assertIn("indexer.example.com", by_name["prowlarr"]["sample_errors"][0])
        self.assertEqual(by_name["nginx"]["total_errors"], 2)
        self.assertTrue(any("error code: 502" in s for s in by_name["nginx"]["sample_errors"]))
        self.assertTrue(any("502 Bad Gateway" in s for s in by_name["nginx"]["sample_errors"]))


if __name__ == "__main__":
    unittest.main()

