"""Tests for web control-plane authentication across every route."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from harness_core.client.server import HarnessAPIApp, resolve_auth_token
from harness_core.core.orchestrator import HarnessOrchestrator

TOKEN = "s3cret-token"


class TestWebAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orch = HarnessOrchestrator(self.temp_dir.name)
        self.app = HarnessAPIApp(self.orch, auth_token=TOKEN)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def request(self, method: str = "GET", path: str = "/v1/tasks", headers: dict | None = None):
        return self.app.handle_request(method, path, headers=headers or {})

    def test_data_routes_require_token(self) -> None:
        status, payload, _ = self.request()
        self.assertEqual(status, 401)
        self.assertEqual(payload, {"error": "Unauthorized"})

    def test_each_token_source_is_accepted(self) -> None:
        for headers in ({"X-Worker-Token": TOKEN}, {"Authorization": f"Bearer {TOKEN}"}):
            status, _, _ = self.request(headers=headers)
            self.assertEqual(status, 200, headers)
        status, _, _ = self.request(path=f"/v1/tasks?token={TOKEN}")
        self.assertEqual(status, 200)

    def test_wrong_token_rejected(self) -> None:
        status, _, _ = self.request(headers={"X-Worker-Token": "nope"})
        self.assertEqual(status, 401)

    def test_probes_are_public(self) -> None:
        for path in ("/livez", "/healthz"):
            status, _, _ = self.request(path=path)
            self.assertNotEqual(status, 401, path)

    def test_dashboard_requires_token_and_embeds_it(self) -> None:
        status, _, _ = self.request(path="/")
        self.assertEqual(status, 401)
        status, page, content_type = self.request(path=f"/?token={TOKEN}")
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "text/html; charset=utf-8")
        self.assertIn(f'const HEX_TOKEN = "{TOKEN}";', page)

    def test_approval_decision_requires_token(self) -> None:
        status, _, _ = self.request(method="POST", path="/v1/approvals/apr_1:decide")
        self.assertEqual(status, 401)

    def test_no_token_configured_means_open(self) -> None:
        app = HarnessAPIApp(self.orch)
        status, _, _ = app.handle_request("GET", "/v1/tasks")
        self.assertEqual(status, 200)
        _, page, _ = app.handle_request("GET", "/")
        self.assertIn('const HEX_TOKEN = "";', page)


class TestResolveAuthToken(unittest.TestCase):
    def test_explicit_token_wins(self) -> None:
        with patch.dict(os.environ, {"HEX_WEB_TOKEN": "env-token"}):
            self.assertEqual(resolve_auth_token("explicit"), "explicit")

    def test_env_token_is_used(self) -> None:
        with patch.dict(os.environ, {"HEX_WEB_TOKEN": "env-token"}):
            self.assertEqual(resolve_auth_token(), "env-token")

    def test_empty_env_means_disabled(self) -> None:
        with patch.dict(os.environ, {"HEX_WEB_TOKEN": "  "}):
            self.assertIsNone(resolve_auth_token())
