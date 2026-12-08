#!/usr/bin/env python3
"""Unit tests for Web QA & Browser Evaluation Tool and Browserless CDP discovery."""

import importlib.util
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

if "playwright" not in sys.modules and importlib.util.find_spec("playwright") is None:
    sys.modules["playwright"] = MagicMock()
    sys.modules["playwright.sync_api"] = MagicMock()

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools import browser_tool
from tools.web_qa import run_web_qa


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"BROWSERLESS_URL", "DOCKER_GATEWAY_IP"}}
    env.update(overrides)
    return env


class TestBrowserToolDiscovery(unittest.TestCase):
    def test_get_default_gateway_ip_parses_proc_net_route(self):
        route_data = (
            "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
            "eth0\t00000000\t00000000\t0001\t0\t0\t0\tFFFFFFFF\n"
            "malformed_line\n"
            "eth0\t000033C6\t00000000\t0001\t0\t0\t0\t00FFFFFF\n"
            "eth0\t00000000\t016433C6\t0003\t0\t0\t0\t00000000\n"
        )
        with patch("builtins.open", mock_open(read_data=route_data)):
            self.assertEqual(browser_tool._get_default_gateway_ip(), "198.51.100.1")

    def test_get_default_gateway_ip_missing_file(self):
        with patch("builtins.open", side_effect=FileNotFoundError):
            self.assertIsNone(browser_tool._get_default_gateway_ip())

    def test_resolve_browserless_url_probes_in_order_and_falls_back(self):
        probed: list[str] = []

        def fake_urlopen(req, timeout=1.5):
            probed.append(req.full_url)
            raise OSError("unreachable")

        with (
            patch.dict(os.environ, _clean_env(DOCKER_GATEWAY_IP="198.51.100.1"), clear=True),
            patch("tools.browser_tool._get_default_gateway_ip", return_value="203.0.113.1"),
            patch("tools.browser_tool._resolve_host_2", return_value="127.0.0.1"),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            resolved = browser_tool.resolve_browserless_url(port=3000)

        self.assertEqual(resolved, "http://127.0.0.1:3000")
        self.assertEqual(
            probed,
            [
                "http://203.0.113.1:3000/json/version",
                "http://198.51.100.1:3000/json/version",
                "http://127.0.0.1:3000/json/version",
            ],
        )

    def test_open_chromium_browser_explicit_url_falls_back_to_local_launch(self):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_p.chromium.connect_over_cdp.side_effect = RuntimeError("CDP unavailable")
        mock_p.chromium.launch.return_value = mock_browser

        with patch.dict(os.environ, _clean_env(BROWSERLESS_URL="http://203.0.113.9:3000"), clear=True):
            browser = browser_tool.open_chromium_browser(mock_p, launch_args=["--no-sandbox"])

        self.assertIs(browser, mock_browser)
        mock_p.chromium.connect_over_cdp.assert_called_once_with("ws://203.0.113.9:3000", timeout=10000)
        mock_p.chromium.launch.assert_called_once_with(headless=True, args=["--no-sandbox"])

    def test_get_content_and_check_health_use_discovered_url(self):
        requested_urls: list[str] = []

        def fake_urlopen(req, timeout=45):
            requested_urls.append(req.full_url)
            resp = MagicMock()
            resp.__enter__.return_value = resp
            if req.full_url.endswith("/pressure"):
                resp.read.return_value = json.dumps({"isAvailable": True}).encode("utf-8")
            else:
                resp.read.return_value = b"<html>ok</html>"
            return resp

        with (
            patch.dict(os.environ, _clean_env(), clear=True),
            patch("tools.browser_tool.resolve_browserless_url", return_value="http://203.0.113.1:3000"),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            html = browser_tool.get_content("http://example.com")
            health = browser_tool.check_health()

        self.assertEqual(html, "<html>ok</html>")
        self.assertEqual(health, {"isAvailable": True})
        self.assertEqual(
            requested_urls,
            [
                "http://203.0.113.1:3000/content",
                "http://203.0.113.1:3000/pressure",
            ],
        )


class TestWebQA(unittest.TestCase):
    @patch("playwright.sync_api.sync_playwright")
    def test_run_web_qa_mock_success(self, mock_playwright):
        mock_p = MagicMock()
        mock_playwright.return_value.__enter__.return_value = mock_p

        mock_browser = MagicMock()
        mock_p.chromium.launch.return_value = mock_browser

        mock_context = MagicMock()
        mock_browser.new_context.return_value = mock_context

        close_order: list[str] = []
        mock_context.close.side_effect = lambda: close_order.append("context")
        mock_browser.close.side_effect = lambda: close_order.append("browser")

        mock_page = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_page.goto.return_value = mock_resp
        mock_page.title.return_value = "Test App"
        mock_page.url = "http://localhost:3000"

        h1_mock = MagicMock()
        h1_mock.inner_text.return_value = "Dashboard"
        mock_page.locator.return_value.all.return_value = [h1_mock]
        mock_page.locator.return_value.count.return_value = 1
        mock_page.get_by_text.return_value.count.return_value = 1

        with patch.dict(os.environ, _clean_env(), clear=True):
            result = run_web_qa(
                url="http://localhost:3000",
                screenshot=False,
                expect_selectors=["h1"],
                expect_texts=["Dashboard"],
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["title"], "Test App")
        self.assertEqual(len(result["assertions"]), 2)
        self.assertTrue(all(a["passed"] for a in result["assertions"]))
        self.assertEqual(close_order, ["context", "browser"])

    @patch("playwright.sync_api.sync_playwright")
    def test_run_web_qa_assertion_failure(self, mock_playwright):
        mock_p = MagicMock()
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_browser = MagicMock()
        mock_p.chromium.launch.return_value = mock_browser
        mock_context = MagicMock()
        mock_browser.new_context.return_value = mock_context
        mock_page = MagicMock()
        mock_context.new_page.return_value = mock_page

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_page.goto.return_value = mock_resp
        mock_page.title.return_value = "Broken App"
        mock_page.url = "http://localhost:3000"

        mock_page.locator.return_value.all.return_value = []
        mock_page.locator.return_value.count.return_value = 0

        with patch.dict(os.environ, _clean_env(), clear=True):
            result = run_web_qa(
                url="http://localhost:3000",
                screenshot=False,
                expect_selectors=[".missing-btn"],
            )

        self.assertFalse(result["success"])
        self.assertEqual(len(result["assertions"]), 1)
        self.assertFalse(result["assertions"][0]["passed"])

    @patch("playwright.sync_api.sync_playwright")
    def test_run_web_qa_falls_back_to_browserless_cdp_from_proc_route(self, mock_playwright):
        mock_p = MagicMock()
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_p.chromium.launch.side_effect = FileNotFoundError("Executable doesn't exist")

        mock_browser = MagicMock()
        mock_p.chromium.connect_over_cdp.return_value = mock_browser
        mock_context = MagicMock()
        mock_browser.new_context.return_value = mock_context
        close_order: list[str] = []
        mock_context.close.side_effect = lambda: close_order.append("context")
        mock_browser.close.side_effect = lambda: close_order.append("browser")

        mock_page = MagicMock()
        mock_context.new_page.return_value = mock_page
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_page.goto.return_value = mock_resp
        mock_page.title.return_value = "Remote Browserless App"
        mock_page.url = "http://example.com"
        mock_page.locator.return_value.all.return_value = []
        mock_page.locator.return_value.count.return_value = 0

        route_data = (
            "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
            "eth0\t00000000\t017100CB\t0003\t0\t0\t0\t00000000\n"
        )

        def fake_urlopen(req, timeout=1.5):
            if req.full_url == "http://203.0.113.1:3000/json/version":
                resp = MagicMock()
                resp.status = 200
                resp.__enter__.return_value = resp
                return resp
            raise OSError("unexpected probe")

        with (
            patch.dict(os.environ, _clean_env(), clear=True),
            patch("builtins.open", return_value=io.StringIO(route_data)),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            result = run_web_qa(url="http://example.com", screenshot=False)

        self.assertTrue(result["success"])
        self.assertEqual(result["title"], "Remote Browserless App")
        mock_p.chromium.connect_over_cdp.assert_called_once_with("ws://203.0.113.1:3000", timeout=10000)
        self.assertEqual(close_order, ["context", "browser"])

    @patch("playwright.sync_api.sync_playwright")
    def test_run_web_qa_explicit_browserless_url_uses_cdp_first(self, mock_playwright):
        mock_p = MagicMock()
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_browser = MagicMock()
        mock_p.chromium.connect_over_cdp.return_value = mock_browser
        mock_context = MagicMock()
        mock_browser.new_context.return_value = mock_context
        close_order: list[str] = []
        mock_context.close.side_effect = lambda: close_order.append("context")
        mock_browser.close.side_effect = lambda: close_order.append("browser")

        mock_page = MagicMock()
        mock_context.new_page.return_value = mock_page
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_page.goto.return_value = mock_resp
        mock_page.title.return_value = "Explicit CDP"
        mock_page.url = "http://example.com"
        mock_page.locator.return_value.all.return_value = []
        mock_page.locator.return_value.count.return_value = 0

        with patch.dict(
            os.environ,
            _clean_env(BROWSERLESS_URL="https://203.0.113.50:3000/?token=test-tok"),
            clear=True,
        ):
            result = run_web_qa(url="http://example.com", screenshot=False)

        self.assertTrue(result["success"])
        mock_p.chromium.launch.assert_not_called()
        mock_p.chromium.connect_over_cdp.assert_called_once_with(
            "wss://203.0.113.50:3000?token=test-tok",
            timeout=10000,
        )
        self.assertEqual(close_order, ["context", "browser"])

    @patch("playwright.sync_api.sync_playwright")
    def test_run_web_qa_closes_context_before_browser_on_navigation_error(self, mock_playwright):
        mock_p = MagicMock()
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_browser = MagicMock()
        mock_p.chromium.launch.return_value = mock_browser
        mock_context = MagicMock()
        mock_browser.new_context.return_value = mock_context
        close_order: list[str] = []
        mock_context.close.side_effect = lambda: close_order.append("context")
        mock_browser.close.side_effect = lambda: close_order.append("browser")

        mock_page = MagicMock()
        mock_context.new_page.return_value = mock_page
        mock_page.goto.side_effect = RuntimeError("net::ERR_CONNECTION_REFUSED")

        with patch.dict(os.environ, _clean_env(), clear=True):
            result = run_web_qa(url="http://localhost:3000", screenshot=False)

        self.assertFalse(result["success"])
        self.assertIn("Navigation failed", result["error"])
        self.assertEqual(close_order, ["context", "browser"])

    @patch("playwright.sync_api.sync_playwright")
    def test_run_web_qa_raises_when_local_and_browserless_unavailable(self, mock_playwright):
        mock_p = MagicMock()
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_p.chromium.launch.side_effect = FileNotFoundError("no local chrome")

        with (
            patch.dict(os.environ, _clean_env(), clear=True),
            patch("tools.browser_tool._get_default_gateway_ip", return_value=None),
            patch("tools.browser_tool._resolve_host_2", return_value="127.0.0.1"),
            patch("urllib.request.urlopen", side_effect=OSError("connection refused")),
            self.assertRaises(RuntimeError),
        ):
            run_web_qa(url="http://example.com", screenshot=False)

        mock_p.chromium.connect_over_cdp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
