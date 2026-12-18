"""End-to-end lane for the web control plane over real loopback HTTP."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from harness_core.client.server import HarnessAPIApp, build_http_handler
from harness_core.core.orchestrator import HarnessOrchestrator


class TestWebHttpE2E(unittest.TestCase):
    """Binds a real ThreadingHTTPServer on an ephemeral loopback port."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        workspace = root / "ws"
        workspace.mkdir()
        cls.orch = HarnessOrchestrator(root / "data", default_workspace=workspace)
        cls.token = "e2e-token"
        app = HarnessAPIApp(cls.orch, auth_token=cls.token)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), build_http_handler(app))
        cls.port = int(cls.server.server_address[1])
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Worker-Token"] = token
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw.strip().startswith(("{", "[")) else raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = raw
            return exc.code, payload

    def test_probe_is_public(self) -> None:
        status, payload = self._request("GET", "/livez")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "alive")

    def test_data_routes_require_auth(self) -> None:
        status, _ = self._request("GET", "/v1/tasks")
        self.assertEqual(status, 401)

    def test_task_lifecycle_over_http(self) -> None:
        status, task = self._request(
            "POST", "/v1/tasks", body={"goal": "http e2e", "auto_execute": False}, token=self.token
        )
        self.assertEqual(status, 201)
        task_id = task["task_id"]

        status, detail = self._request("GET", f"/v1/tasks/{task_id}", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(detail["task_id"], task_id)

        status, diff = self._request("GET", f"/v1/tasks/{task_id}/diff", token=self.token)
        self.assertEqual(status, 200)
        self.assertIn("diff", diff)

        status, audit = self._request("GET", "/v1/audit", token=self.token)
        self.assertEqual(status, 200)
        self.assertTrue(any(entry["route"] == "/v1/tasks" for entry in audit["entries"]))

    def test_session_cookie_over_http(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/auth/session",
            data=json.dumps({"token": self.token}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            cookie = response.headers.get("Set-Cookie", "")
            self.assertIn("hex_session=", cookie)
        cookie_header = cookie.split(";", 1)[0]
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/tasks", headers={"Cookie": cookie_header}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)

    def test_dashboard_embeds_the_token(self) -> None:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/?token={self.token}", timeout=10
        ) as response:
            page = response.read().decode("utf-8")
        self.assertIn(f'const HEX_TOKEN = "{self.token}";', page)
