"""Transport edge tests for the MCP client (framing, closed transports)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from harness_core.mcp_client import StdioMCPTransport

CONTENT_LENGTH_SERVER = r'''
import json
import sys


def read_message():
    # The client writes newline-delimited JSON; this server answers with
    # Content-Length framing to exercise the client's framing parser.
    line = sys.stdin.buffer.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


def write_message(payload):
    data = json.dumps(payload).encode()
    sys.stdout.buffer.write(f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
    sys.stdout.buffer.flush()


while True:
    message = read_message()
    request_id = message.get("id")
    if message.get("method") == "initialize":
        write_message({"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "content-length-server"}}})
    elif request_id is not None:
        write_message({"jsonrpc": "2.0", "id": request_id, "result": {"echo": message.get("method")}})
'''


class TestStdioTransportEdges(unittest.TestCase):
    def test_content_length_framing_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "server.py"
            script.write_text(CONTENT_LENGTH_SERVER, encoding="utf-8")
            transport = StdioMCPTransport([sys.executable, str(script)])
            try:
                result = transport.send_request(
                    "initialize", {"protocolVersion": "2024-11-05"}, timeout=10
                )
                echoed = transport.send_request("ping", {}, timeout=10)
            finally:
                transport.close()
        self.assertEqual(result["serverInfo"]["name"], "content-length-server")
        self.assertEqual(echoed, {"echo": "ping"})

    def test_closed_transport_rejects_requests(self) -> None:
        transport = StdioMCPTransport([sys.executable, "-c", "import sys; sys.stdin.read()"])
        transport.close()
        with self.assertRaises(ConnectionError):
            transport.send_request("ping", {}, timeout=1)


class TestHttpTransportEdges(unittest.TestCase):
    def _transport(self, url: str = "http://127.0.0.1:9/mcp"):
        from harness_core.mcp_client import HttpSSEMCPTransport

        return HttpSSEMCPTransport(url)

    def test_close_marks_closed(self) -> None:
        transport = self._transport()
        transport.close()
        with self.assertRaises(ConnectionError):
            transport.send_request("ping", {}, timeout=1)

    def test_unreachable_endpoint_raises_connection_error(self) -> None:
        transport = self._transport()
        try:
            with self.assertRaises((ConnectionError, TimeoutError)):
                transport.send_request("ping", {}, timeout=1)
        finally:
            transport.close()


class TestRiskClassificationEdges(unittest.TestCase):
    def test_unknown_override_does_not_apply(self) -> None:
        from harness_core.core.models import RiskClass

        from harness_core.mcp_client import classify_mcp_tool_risk

        heuristic = classify_mcp_tool_risk("read_file", "reads a file")
        self.assertEqual(
            classify_mcp_tool_risk("read_file", "reads a file", {"other": RiskClass.R4}), heuristic
        )

    def test_destructive_keywords_raise_risk(self) -> None:
        from harness_core.core.models import RiskClass

        from harness_core.mcp_client import classify_mcp_tool_risk

        risk = classify_mcp_tool_risk("run_shell", "deletes files with rm -rf")
        self.assertGreaterEqual(
            list(RiskClass).index(risk), list(RiskClass).index(RiskClass.R2)
        )
