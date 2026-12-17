"""Standard ACP compatibility: helpers, initialize, updates and notifications."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from harness_core.client.acp import ACPServer
from harness_core.client.acp_standard import (
    is_standard_initialize,
    standard_initialize_fields,
    standard_update,
)

from tests import REPO_ROOT
from tests.client.test_acp_wire_contract import WireFakeOrchestrator

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "acp_standard"


class TestAcpStandardHelpers(unittest.TestCase):
    def test_is_standard_initialize(self) -> None:
        self.assertTrue(is_standard_initialize({"protocolVersion": 1, "clientCapabilities": {}}))
        self.assertFalse(is_standard_initialize({"protocolVersion": 1, "hexContractVersion": 5}))
        self.assertFalse(is_standard_initialize({"protocolVersion": True}))
        self.assertFalse(is_standard_initialize({"hexContractVersion": 5}))
        self.assertFalse(is_standard_initialize({}))

    def test_standard_initialize_fields(self) -> None:
        fields = standard_initialize_fields("1.2.3")
        self.assertEqual(fields["protocolVersion"], 1)
        self.assertEqual(fields["agentInfo"], {"name": "HEX", "version": "1.2.3"})
        self.assertEqual(fields["authMethods"], [])
        self.assertEqual(
            fields["agentCapabilities"]["promptCapabilities"],
            {"image": True, "audio": False, "embeddedContext": True},
        )

    def test_standard_update_mapping(self) -> None:
        self.assertEqual(
            standard_update({"updateType": "agent_response", "delta": "hi"}),
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}},
        )
        thought = standard_update({"updateType": "agent_thought", "delta": "hm"})
        self.assertEqual(thought["sessionUpdate"], "agent_thought_chunk")
        self.assertEqual(
            standard_update({"updateType": "tool", "tool": {"eventType": "start", "callId": "c1", "toolId": "read"}}),
            {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "read", "status": "in_progress"},
        )
        self.assertEqual(
            standard_update({"updateType": "tool", "tool": {"eventType": "error", "callId": "c1"}})["status"],
            "failed",
        )
        self.assertEqual(
            standard_update({"updateType": "mode", "mode": "plan"}),
            {"sessionUpdate": "current_mode_update", "currentModeId": "plan"},
        )
        self.assertIsNone(standard_update({"updateType": "title", "title": "x"}))
        self.assertIsNone(standard_update({"updateType": "agent_response", "delta": ""}))


class TestAcpStandardServer(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.server = ACPServer(
            orchestrator=WireFakeOrchestrator(stream=True, tools=True),
            workspace_root=self.temp.name,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _initialize(self, params: dict) -> dict:
        response = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
        )
        return response["result"]

    def test_standard_initialize_merges_standard_fields(self) -> None:
        result = self._initialize({"protocolVersion": 1, "clientCapabilities": {}})
        self.assertEqual(result["protocolVersion"], 1)
        self.assertEqual(result["agentInfo"]["name"], "HEX")
        self.assertIn("agentCapabilities", result)
        # HEX extras stay for HEX-native consumers.
        self.assertEqual(result["protocolDialect"], "hex-private-acp/1")
        self.assertIn("capabilities", result)
        self.assertTrue(self.server._standard_acp)

    def test_native_initialize_stays_private(self) -> None:
        result = self._initialize({"hexContractVersion": 1})
        self.assertEqual(result["protocolVersion"], "2024-11-05")
        self.assertNotIn("agentCapabilities", result)
        self.assertFalse(self.server._standard_acp)

    def test_initialize_matches_golden_fixture(self) -> None:
        result = self._initialize({"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": True}}})
        normalized = json.loads(json.dumps(result))
        normalized["agentInfo"]["version"] = "<version>"
        normalized["serverInfo"]["version"] = "<version>"
        golden = json.loads((FIXTURE_DIR / "initialize_standard.json").read_text(encoding="utf-8"))
        self.assertEqual(normalized, golden)

    def test_session_update_carries_standard_update(self) -> None:
        self._initialize({"protocolVersion": 1, "clientCapabilities": {}})
        new = self.server.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": self.temp.name}}
        )
        session_id = new["result"]["sessionId"]
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": "hello"}],
                    },
                }
            )
        updates = [json.loads(line)["params"] for line in buf.getvalue().splitlines() if line.strip()]
        self.assertTrue(updates)
        chunks = [update["update"] for update in updates if "update" in update]
        self.assertTrue(any(chunk["sessionUpdate"] == "agent_message_chunk" for chunk in chunks))
        # HEX's private fields remain for HEX-native clients.
        self.assertTrue(all("updateType" in update for update in updates))

    def test_cancel_notification_gets_no_response(self) -> None:
        lines = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1, "clientCapabilities": {}},
                }
            ),
            json.dumps(
                {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "acp_sess_unknown"}}
            ),
        ]
        buf = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("\n".join(lines) + "\n")), redirect_stdout(buf):
            self.server.run_stdio()
        responses = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0]["id"], 1)
