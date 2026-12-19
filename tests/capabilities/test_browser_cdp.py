"""Tests for CDP browser automation against a fake local CDP websocket server."""

from __future__ import annotations

import base64
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from harness_core.capabilities.browser import HeadlessBrowserSession
from harness_core.capabilities.browser_cdp import CDPBrowserSession, CDPError, CDPSession
from websockets.sync.server import serve


def _fake_handler(ws) -> None:
    for raw in ws:
        message = json.loads(raw)
        method = message.get("method")
        params = message.get("params") or {}
        if method == "Never.respond":
            continue
        if method == "Unknown.fail":
            ws.send(json.dumps({"id": message["id"], "error": {"code": -32601, "message": "no such method"}}))
            continue
        if method == "Runtime.evaluate":
            expression = str(params.get("expression", ""))
            if "document.readyState" in expression:
                value = "complete"
            elif "location.href" in expression:
                value = {"url": "https://example.com/", "title": "Example"}
            elif "document.body" in expression:
                value = "hello page"
            elif "no-value" in expression:
                result = {"result": {"type": "object", "description": "Object"}}
                ws.send(json.dumps({"id": message["id"], "result": result}))
                continue
            elif "getBoundingClientRect" in expression:
                if "missing" in expression:
                    value = None
                else:
                    value = {"tag": "h1", "text": "hello", "id": "x", "classes": "", "rect": {"x": 1, "y": 2, "width": 3, "height": 4}}
            elif "el.style.outline" in expression:
                value = "NOT_FOUND" if "missing" in expression else "HIGHLIGHTED"
            elif "querySelector" in expression and "el.click" in expression:
                value = "CLICKED"
            elif "querySelector" in expression and "el.value" in expression:
                value = "TYPED"
            else:
                value = expression
            result = {"result": {"type": "string", "value": value}}
        elif method == "Page.captureScreenshot":
            result = {"data": base64.b64encode(b"\x89PNG-fake").decode("ascii")}
        elif method == "Accessibility.getFullAXTree":
            result = {"nodes": [{"role": {"value": "button"}, "name": {"value": "OK"}}]}
        else:
            result = {}
        ws.send(json.dumps({"id": message["id"], "result": result}))


class _CDPServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = serve(_fake_handler, "127.0.0.1", 0)
        cls.endpoint = f"ws://127.0.0.1:{cls.server.socket.getsockname()[1]}/devtools/page/1"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()


class TestCDPBrowserSession(_CDPServerCase):
    def setUp(self) -> None:
        self.session = CDPBrowserSession(self.endpoint, timeout=5)
        self.session.connect()
        self._tmp = TemporaryDirectory()

    def tearDown(self) -> None:
        self.session.close()
        self._tmp.cleanup()

    def test_evaluate_returns_value(self) -> None:
        result = self.session.evaluate("1 + 1")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.content, "1 + 1")

    def test_navigate_waits_and_reports(self) -> None:
        result = self.session.navigate("https://example.com")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.url, "https://example.com/")
        self.assertEqual(result.title, "Example")
        self.assertEqual(result.content, "hello page")

    def test_click_and_type(self) -> None:
        click = self.session.click("#go")
        self.assertTrue(click.ok, click.error)
        self.assertEqual(click.content, "CLICKED")
        typed = self.session.type("#name", "hex")
        self.assertTrue(typed.ok, typed.error)
        self.assertEqual(typed.content, "TYPED")

    def test_screenshot_writes_file(self) -> None:
        target = Path(self._tmp.name) / "shot.png"
        result = self.session.screenshot(target)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(Path(result.screenshot_path).read_bytes(), b"\x89PNG-fake")

    def test_snapshot_accessibility_tree(self) -> None:
        result = self.session.snapshot()
        self.assertTrue(result.ok, result.error)
        self.assertIn("button: OK", result.content)

    def test_error_response_raises_cdp_error(self) -> None:
        with self.assertRaises(CDPError):
            self.session.session.call("Unknown.fail")

    def test_timeout_is_bounded(self) -> None:
        session = CDPSession(self.endpoint, timeout=0.3)
        session.connect()
        try:
            with self.assertRaises(TimeoutError):
                session.call("Never.respond")
        finally:
            session.close()

    def test_call_before_connect_raises(self) -> None:
        fresh = CDPSession(self.endpoint, timeout=2)
        try:
            with self.assertRaises(ConnectionError):
                fresh.call("Page.enable")
        finally:
            fresh.close()


class TestBrowserSessionCDPDelegation(_CDPServerCase):
    def test_unsupported_actions_delegate_when_attached(self) -> None:
        browser = HeadlessBrowserSession("task-cdp")
        try:
            before = browser.click("#go")
            self.assertFalse(before.ok)
            attached = browser.attach_cdp(self.endpoint, timeout=5)
            self.assertTrue(attached.ok)
            self.assertTrue(browser.click("#go").ok)
            self.assertTrue(browser.type("#name", "hex").ok)
            self.assertTrue(browser.evaluate("2 + 2").ok)
        finally:
            browser.close()


    def _cdp_session(self) -> CDPBrowserSession:
        session = CDPBrowserSession(self.endpoint, timeout=5)
        session.connect()
        self.addCleanup(session.close)
        return session

    def test_evaluate_description_fallback(self) -> None:
        result = self._cdp_session().evaluate("no-value")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.content, "Object")

    def test_run_reports_operation_errors(self) -> None:
        from unittest.mock import patch

        session = self._cdp_session()
        with patch.object(session.session, "call", side_effect=CDPError("rpc failed")):
            result = session.evaluate("1 + 1")
        self.assertFalse(result.ok)
        self.assertIn("rpc failed", str(result.error))

    def test_query_element(self) -> None:
        result = self._cdp_session().query_element("#x")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(json.loads(result.content)["tag"], "h1")

    def test_query_element_missing(self) -> None:
        result = self._cdp_session().query_element("#missing")
        self.assertFalse(result.ok)
        self.assertIn("not found", str(result.error))

    def test_highlight(self) -> None:
        result = self._cdp_session().highlight("#x")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.content, "HIGHLIGHTED")
        missing = self._cdp_session().highlight("#missing")
        self.assertFalse(missing.ok)

    def test_record_step_writes_artifacts(self) -> None:
        from harness_core.capabilities.browser_cdp import record_step

        session = self._cdp_session()
        with TemporaryDirectory() as tmp:
            first = record_step(session, tmp, "after login")
            self.assertEqual(first.url, "https://example.com/")
            self.assertEqual(first.title, "Example")
            self.assertTrue(Path(first.screenshot_path).is_file())
            self.assertTrue(Path(first.ax_snapshot_path).is_file())
            self.assertEqual(len(list(Path(tmp).glob("000-after-login.*"))), 3)
            second = record_step(session, tmp, "after login")
        self.assertNotEqual(second.screenshot_path, first.screenshot_path)
        self.assertTrue(second.screenshot_path.endswith("001-after-login.png"))


class TestCloudBrowserProvider(unittest.TestCase):
    def test_create_endpoint_from_provider_response(self) -> None:
        from harness_core.capabilities.browser_cdp import HttpCloudBrowserProvider

        calls: list[tuple[str, dict, dict]] = []

        def request(url, headers, payload):
            calls.append((url, headers, payload))
            return {"connectUrl": "wss://remote.example/devtools/page/1"}

        provider = HttpCloudBrowserProvider(
            "https://api.browserbase.example/v1/sessions", "token-1", request=request
        )
        self.assertEqual(provider.create_endpoint(), "wss://remote.example/devtools/page/1")
        self.assertEqual(calls[0][0], "https://api.browserbase.example/v1/sessions")
        self.assertEqual(calls[0][1]["Authorization"], "Bearer token-1")

    def test_missing_endpoint_is_an_error(self) -> None:
        from harness_core.capabilities.browser_cdp import HttpCloudBrowserProvider

        provider = HttpCloudBrowserProvider(
            "https://api.example/sessions", request=lambda url, headers, payload: {}
        )
        with self.assertRaises(CDPError):
            provider.create_endpoint()

    def test_empty_url_rejected(self) -> None:
        from harness_core.capabilities.browser_cdp import HttpCloudBrowserProvider

        with self.assertRaises(ValueError):
            HttpCloudBrowserProvider("")
