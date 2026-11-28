"""Phase 1 tests for ACP session mode state, slash commands, and persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness_core.client.acp import ACPServer


class RecordingOrchestrator:
    def __init__(self) -> None:
        self.requests = []
        self.ledger = None

    def submit_task(self, req):
        self.requests.append(req)
        return {"task_id": f"tsk_mode_{len(self.requests)}"}

    def execute_task(self, task_id, stream_callback=None, tool_callback=None):
        return {"status": "SUCCEEDED", "payload": {"result": "ok"}}


class TestAcpSessionMode(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.orch = RecordingOrchestrator()
        self.server = ACPServer(orchestrator=self.orch, workspace_root=self.ws)
        self.server._emit = lambda _obj: None

    def _req(self, method: str, params: dict) -> dict:
        return self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def test_session_new_defaults_agent_and_accepts_plan_mode(self) -> None:
        default_res = self._req("session/new", {"cwd": str(self.ws)})["result"]
        self.assertEqual(default_res["mode"], "agent")

        plan_res = self._req("session/new", {"cwd": str(self.ws), "mode": "ask"})["result"]
        self.assertEqual(plan_res["mode"], "plan")

        bad = self._req("session/new", {"cwd": str(self.ws), "mode": "godmode"})
        self.assertIn("error", bad)

    def test_slash_mode_commands_switch_and_persist_across_restart(self) -> None:
        sid = self._req("session/new", {"cwd": str(self.ws)})["result"]["sessionId"]

        inspect_res = self._req("session/command", {"sessionId": sid, "command": "/mode"})["result"]
        self.assertFalse(inspect_res["isError"])
        self.assertEqual(inspect_res["mode"], "agent")

        for cmd, args, expected in [
            ("/mode", "plan", "plan"),
            ("/code", "", "code"),
            ("/agent", "", "agent"),
            ("/ask", "", "plan"),
            ("/m", "code", "code"),
            ("/plan", "redesign bridge", "plan"),
        ]:
            res = self._req("session/command", {"sessionId": sid, "command": cmd, "args": args})["result"]
            self.assertFalse(res["isError"], f"{cmd} {args}: {res}")
            self.assertEqual(res["mode"], expected)

        bad = self._req("session/command", {"sessionId": sid, "command": "/mode", "args": "invalid"})["result"]
        self.assertTrue(bad["isError"])

        restarted = ACPServer(orchestrator=RecordingOrchestrator(), workspace_root=self.ws)
        restarted._emit = lambda _obj: None
        loaded = restarted.handle_request(
            {"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": sid}}
        )["result"]
        self.assertEqual(loaded["mode"], "plan")

        listed = restarted.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "session/list", "params": {}}
        )["result"]["sessions"]
        self.assertEqual(listed[0]["mode"], "plan")

    def test_prompt_forwards_and_updates_session_mode(self) -> None:
        sid = self._req("session/new", {"cwd": str(self.ws)})["result"]["sessionId"]
        self._req("session/command", {"sessionId": sid, "command": "/plan"})

        res1 = self._req("session/prompt", {"sessionId": sid, "prompt": "design schema"})
        self.assertIn("result", res1)
        self.assertEqual(self.orch.requests[0].constraints["mode"], "plan")

        res2 = self._req(
            "session/prompt",
            {"sessionId": sid, "prompt": "implement", "mode": "code"},
        )
        self.assertIn("result", res2)
        self.assertEqual(self.orch.requests[1].constraints["mode"], "code")
        self.assertEqual(self.server.sessions[sid].mode, "code")

        bad = self._req(
            "session/prompt",
            {"sessionId": sid, "prompt": "bad", "mode": "invalid"},
        )
        self.assertIn("error", bad)


if __name__ == "__main__":
    unittest.main()
