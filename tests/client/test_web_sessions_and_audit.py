"""Tests for web session cookies and the control-plane audit log."""

from __future__ import annotations

import tempfile
import time
import unittest
from http import HTTPStatus
from unittest.mock import patch

from harness_core.client.server import SESSION_COOKIE, HarnessAPIApp
from harness_core.core.orchestrator import HarnessOrchestrator

TOKEN = "s3cret-token"


class TestSessionsAndAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orch = HarnessOrchestrator(self.temp_dir.name)
        self.app = HarnessAPIApp(self.orch, auth_token=TOKEN)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _login(self) -> str:
        extra: dict[str, str] = {}
        status, _, _ = self.app.handle_request(
            "POST", "/v1/auth/session", body={"token": TOKEN}, extra_headers=extra
        )
        self.assertEqual(status, HTTPStatus.OK)
        cookie = extra["Set-Cookie"]
        self.assertIn(f"{SESSION_COOKIE}=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return cookie.split(";", 1)[0]

    def test_cookie_grants_access(self) -> None:
        cookie = self._login()
        status, _, _ = self.app.handle_request("GET", "/v1/tasks", headers={"Cookie": cookie})
        self.assertEqual(status, HTTPStatus.OK)

    def test_tampered_cookie_rejected(self) -> None:
        cookie = self._login()
        tampered = cookie[:-4] + "0000"
        status, _, _ = self.app.handle_request("GET", "/v1/tasks", headers={"Cookie": tampered})
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED)

    def test_expired_cookie_rejected(self) -> None:
        cookie = self._login()
        with patch("harness_core.client.server.time.time", return_value=time.time() + 13 * 3600):
            status, _, _ = self.app.handle_request("GET", "/v1/tasks", headers={"Cookie": cookie})
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED)

    def test_wrong_token_is_rejected_and_audited(self) -> None:
        extra: dict[str, str] = {}
        status, _, _ = self.app.handle_request(
            "POST", "/v1/auth/session", body={"token": "nope"}, extra_headers=extra
        )
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED)
        self.assertNotIn("Set-Cookie", extra)
        entry = self.app._audit_log().entries()[0]
        self.assertEqual(entry["action"], "auth.login")
        self.assertEqual(entry["outcome"], "denied")

    def test_logout_clears_cookie(self) -> None:
        extra: dict[str, str] = {}
        status, _, _ = self.app.handle_request("DELETE", "/v1/auth/session", extra_headers=extra)
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("Max-Age=0", extra["Set-Cookie"])

    def test_whoami(self) -> None:
        status, payload, _ = self.app.handle_request(
            "GET", "/v1/auth/whoami", headers={"X-Worker-Token": TOKEN}
        )
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(payload["actor"], "operator")
        self.assertFalse(payload["authDisabled"])

    def test_audit_endpoint_requires_auth(self) -> None:
        status, _, _ = self.app.handle_request("GET", "/v1/audit")
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED)

    def test_mutations_are_audited(self) -> None:
        status, _, _ = self.app.handle_request(
            "POST",
            "/v1/tasks",
            body={"goal": "audited", "auto_execute": False},
            headers={"X-Worker-Token": TOKEN},
        )
        self.assertEqual(status, HTTPStatus.CREATED)
        status, payload, _ = self.app.handle_request(
            "GET", "/v1/audit", headers={"X-Worker-Token": TOKEN}
        )
        self.assertEqual(status, HTTPStatus.OK)
        entry = payload["entries"][0]
        self.assertEqual(entry["action"], "api.mutation")
        self.assertEqual(entry["route"], "/v1/tasks")
        self.assertEqual(entry["actor"], "operator")

    def test_unauthenticated_mutations_are_audited_as_anonymous(self) -> None:
        status, _, _ = self.app.handle_request("POST", "/v1/tasks", body={"goal": "nope"})
        self.assertEqual(status, HTTPStatus.UNAUTHORIZED)
        entry = self.app._audit_log().entries()[0]
        self.assertEqual(entry["actor"], "anonymous")
        self.assertEqual(entry["outcome"], "error")

    def test_session_route_without_auth_configured(self) -> None:
        app = HarnessAPIApp(self.orch)
        status, _, _ = app.handle_request("POST", "/v1/auth/session", body={"token": "x"})
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)
