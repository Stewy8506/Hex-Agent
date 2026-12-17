"""Tests for LSP incremental edits, code actions, rename and workspace-edit application."""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from harness_core.lsp.client import LSPClient, StdioLSPTransport, path_to_uri

MOCK_LSP_SERVER = r'''
import json
import sys

RECORD = sys.argv[1]


def send(payload):
    data = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
    sys.stdout.buffer.flush()


def record(method, params):
    with open(RECORD, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"method": method, "params": params}) + "\n")


while True:
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            sys.exit(0)
        line = line.strip()
        if not line:
            if length is not None:
                break
            continue
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    body = b""
    while len(body) < length:
        chunk = sys.stdin.buffer.read(length - len(body))
        if not chunk:
            sys.exit(0)
        body += chunk
    message = json.loads(body.decode("utf-8"))
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        record(method, message.get("params"))
        send({"jsonrpc": "2.0", "id": request_id, "result": {"capabilities": {"codeActionProvider": True, "renameProvider": True}}})
    elif method == "textDocument/didChange":
        record(method, message.get("params"))
    elif method == "textDocument/codeAction":
        send({"jsonrpc": "2.0", "id": request_id, "result": [{"title": "Fix it", "kind": "quickfix"}]})
    elif method == "textDocument/rename":
        uri = message["params"]["textDocument"]["uri"]
        send({"jsonrpc": "2.0", "id": request_id, "result": {"changes": {uri: [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}, "newText": "renamed"}]}}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": request_id, "result": None})
    elif method == "exit":
        sys.exit(0)
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id, "result": None})
'''


class TestLSPDepth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.record_file = self.tmp / "record.jsonl"
        server = self.tmp / "server.py"
        server.write_text(MOCK_LSP_SERVER, encoding="utf-8")
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()
        self.transport = StdioLSPTransport(command=[sys.executable, str(server), str(self.record_file)])
        self.client = LSPClient(transport=self.transport, workspace_root=self.workspace)
        self.client.initialize()
        self.target = self.workspace / "module.py"
        self.target.write_text("foo = 1\nbar = 2\n", encoding="utf-8")

    def tearDown(self) -> None:
        with contextlib.suppress(Exception):
            self.client.shutdown(timeout=2)
        self._tmp.cleanup()

    def _records(self) -> list[dict]:
        if not self.record_file.exists():
            return []
        return [json.loads(line) for line in self.record_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _wait_for_record(self, method: str, timeout: float = 3.0) -> dict:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for record in self._records():
                if record["method"] == method:
                    return record
            time.sleep(0.02)
        raise AssertionError(f"no {method} notification recorded within {timeout}s")

    def test_initialize_advertises_incremental_sync_and_actions(self) -> None:
        initialize = next(record for record in self._records() if record["method"] == "initialize")
        capabilities = initialize["params"]["capabilities"]["textDocument"]
        self.assertEqual(capabilities["synchronization"]["change"], 2)
        self.assertIn("codeAction", capabilities)
        self.assertIn("rename", capabilities)

    def test_did_change_ranges_sends_incremental_changes(self) -> None:
        self.client.did_change_ranges(
            self.target,
            [
                {
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                    "text": "baz",
                }
            ],
        )
        change = self._wait_for_record("textDocument/didChange")
        payload = change["params"]
        self.assertEqual(payload["contentChanges"][0]["text"], "baz")
        self.assertEqual(payload["contentChanges"][0]["range"]["end"]["character"], 3)
        self.assertEqual(payload["textDocument"]["version"], 2)

    def test_did_change_ranges_rejects_change_without_text(self) -> None:
        with self.assertRaises(ValueError):
            self.client.did_change_ranges(self.target, [{"range": {}}])

    def test_code_action(self) -> None:
        actions = self.client.code_action(self.target, 0, 0)
        self.assertEqual(actions[0]["title"], "Fix it")

    def test_rename_returns_workspace_edit(self) -> None:
        edit = self.client.rename(self.target, 0, 1, "renamed")
        self.assertIn(path_to_uri(self.target), edit["changes"])

    def test_apply_workspace_edit(self) -> None:
        uri = path_to_uri(self.target)
        changed = self.client.apply_workspace_edit(
            {
                "changes": {
                    uri: [
                        {
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                            "newText": "baz",
                        },
                        {
                            "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 3}},
                            "newText": "qux",
                        },
                    ]
                }
            }
        )
        self.assertEqual(changed, [str(self.target)])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "baz = 1\nqux = 2\n")

    def test_apply_workspace_edit_refuses_outside_workspace(self) -> None:
        outside = self.tmp / "outside.py"
        outside.write_text("x\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            self.client.apply_workspace_edit(
                {
                    "changes": {
                        path_to_uri(outside): [
                            {
                                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
                                "newText": "y",
                            }
                        ]
                    }
                }
            )

    def test_apply_workspace_edit_missing_file(self) -> None:
        missing = self.workspace / "missing.py"
        with self.assertRaises(FileNotFoundError):
            self.client.apply_workspace_edit(
                {
                    "changes": {
                        path_to_uri(missing): [
                            {
                                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                                "newText": "y",
                            }
                        ]
                    }
                }
            )
