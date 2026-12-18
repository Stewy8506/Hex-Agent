"""Standard ACP client capabilities (fs/*, terminal/*) and server->client plumbing."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from typing import Any
from unittest.mock import patch

from harness_core.client.acp import ACPServer
from harness_core.client.acp_standard import ACPClientError, ACPClientTimeout

from tests.client.test_acp_wire_contract import WireFakeOrchestrator


class TestServerToClientRequests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.server = ACPServer(
            orchestrator=WireFakeOrchestrator(stream=False, tools=False),
            workspace_root=self._tmp.name,
        )
        self.captured: list[dict[str, Any]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _answer_next(self, result: dict[str, Any] | None = None, error: dict | None = None) -> None:
        """Make the next emitted request answered synchronously by a fake client."""

        def fake_emit(message: dict[str, Any]) -> None:
            self.captured.append(message)
            response: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
            if error is not None:
                response["error"] = error
            else:
                response["result"] = result or {}
            self.server._resolve_client_response(response)

        self.server._emit = fake_emit

    def test_fs_read_round_trip(self) -> None:
        self.server._acp_client_capabilities = {"fs": {"readTextFile": True}}
        self._answer_next({"content": "file body"})
        self.assertEqual(
            self.server.client_read_text_file("s1", "/tmp/a.txt", line=3, limit=10), "file body"
        )
        request = self.captured[0]
        self.assertEqual(request["method"], "fs/read_text_file")
        self.assertEqual(
            request["params"], {"sessionId": "s1", "path": "/tmp/a.txt", "line": 3, "limit": 10}
        )

    def test_fs_write_round_trip(self) -> None:
        self.server._acp_client_capabilities = {"fs": {"writeTextFile": True}}
        self._answer_next({})
        self.server.client_write_text_file("s1", "/tmp/a.txt", "new body")
        self.assertEqual(self.captured[0]["params"]["content"], "new body")

    def test_terminal_round_trip(self) -> None:
        self.server._acp_client_capabilities = {"terminal": True}
        self._answer_next({"terminalId": "term-1"})
        self.assertEqual(
            self.server.client_terminal_create("s1", "pytest", args=["-q"], cwd="/w"), "term-1"
        )
        self.assertEqual(self.captured[0]["method"], "terminal/create")

        self._answer_next({"output": "ok", "truncated": False})
        self.assertEqual(self.server.client_terminal_output("s1", "term-1")["output"], "ok")
        self._answer_next({"exitCode": 0})
        self.assertEqual(self.server.client_terminal_wait("s1", "term-1")["exitCode"], 0)
        self._answer_next({})
        self.server.client_terminal_kill("s1", "term-1")
        self.server.client_terminal_release("s1", "term-1")
        self.assertEqual(
            [message["method"] for message in self.captured[-2:]], ["terminal/kill", "terminal/release"]
        )

    def test_unadvertised_capability_raises(self) -> None:
        with self.assertRaises(ACPClientError):
            self.server.client_read_text_file("s1", "/tmp/a.txt")
        self.assertEqual(self.captured, [])

    def test_timeout_leaves_no_pending_entry(self) -> None:
        self.server._acp_client_capabilities = {"fs": {"readTextFile": True}}
        self.server._emit = self.captured.append
        with self.assertRaises(ACPClientTimeout):
            self.server.client_read_text_file("s1", "/tmp/a.txt", timeout=0.05)
        self.assertEqual(self.server._client_pending, {})

    def test_client_error_raises(self) -> None:
        self.server._acp_client_capabilities = {"fs": {"readTextFile": True}}
        self._answer_next(error={"code": -32000, "message": "denied"})
        with self.assertRaises(ACPClientError):
            self.server.client_read_text_file("s1", "/tmp/a.txt")

    def test_unknown_response_is_not_consumed(self) -> None:
        self.assertFalse(self.server._resolve_client_response({"id": "nope", "result": {}}))

    def test_initialize_records_client_capabilities(self) -> None:
        response = self.server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"readTextFile": True}, "terminal": True},
                },
            }
        )
        self.assertIn("result", response)
        self.assertTrue(self.server._standard_acp)
        self.assertEqual(
            self.server._acp_client_capabilities,
            {"fs": {"readTextFile": True}, "terminal": True},
        )

    def test_stdio_routes_client_responses(self) -> None:
        event = threading.Event()
        box: dict[str, Any] = {}
        self.server._client_pending["hex-srv-1"] = (event, box)
        lines = [json.dumps({"jsonrpc": "2.0", "id": "hex-srv-1", "result": {"ok": True}}) + "\n"]
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("".join(lines))), redirect_stdout(output):
            self.server.run_stdio()
        self.assertTrue(event.is_set())
        self.assertEqual(box["result"], {"ok": True})
        emitted = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
        self.assertFalse(any(message.get("id") == "hex-srv-1" for message in emitted))
