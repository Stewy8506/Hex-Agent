"""Tests for control-plane bind safety."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from harness_core.client.server import (
    HarnessAPIApp,
    check_bind_safety,
    is_loopback_host,
    run_http_server,
)


class TestBindSafety(unittest.TestCase):
    def test_loopback_detection(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
            self.assertFalse(is_loopback_host(host), host)

    def test_loopback_bind_is_always_allowed(self) -> None:
        check_bind_safety("127.0.0.1", None)

    def test_public_bind_without_token_is_refused(self) -> None:
        for host in ("0.0.0.0", "192.168.1.5", "example.com"):
            with self.assertRaises(RuntimeError, msg=host):
                check_bind_safety(host, None)

    def test_public_bind_with_token_is_allowed(self) -> None:
        check_bind_safety("0.0.0.0", "secret-token")

    def test_run_http_server_checks_before_binding(self) -> None:
        orchestrator = MagicMock()
        with patch("harness_core.client.server.ThreadingHTTPServer") as server_cls, patch.dict(
            "os.environ", {"HEX_WEB_TOKEN": ""}
        ):
            with self.assertRaises(RuntimeError):
                run_http_server(orchestrator, host="0.0.0.0", port=8420)
            server_cls.assert_not_called()

    def test_app_still_constructible(self) -> None:
        import tempfile

        from harness_core.core.orchestrator import HarnessOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            app = HarnessAPIApp(HarnessOrchestrator(tmp))
            self.assertIsNone(app.auth_token)
