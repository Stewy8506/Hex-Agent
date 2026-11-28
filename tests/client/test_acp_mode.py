"""Session mode state, slash commands, and restart defaults."""

from __future__ import annotations

import json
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

    def test_slash_mode_commands_are_live_only_and_reload_defaults_agent(self) -> None:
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
        self.assertEqual(loaded["mode"], "agent")

        listed = restarted.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "session/list", "params": {}}
        )["result"]["sessions"]
        self.assertEqual(listed[0].get("mode", "agent"), "agent")
        metadata = json.loads((self.ws / ".hex" / "data" / "acp_sessions" / f"{sid}.json").read_text())
        self.assertNotIn("mode", metadata)

    def test_session_load_hydrates_workspace_todos(self) -> None:
        sid = self._req("session/new", {"cwd": str(self.ws)})["result"]["sessionId"]
        todo_dir = self.ws / ".hex"
        todo_dir.mkdir(exist_ok=True)
        (todo_dir / "todo.json").write_text(
            json.dumps([
                {
                    "id": 7,
                    "content": "Review protocol",
                    "status": "in_progress",
                    "parent": "6",
                    "updated_at": "2026-11-29T00:00:00Z",
                }
            ]),
            encoding="utf-8",
        )
        emitted: list[dict] = []
        self.server._emit = emitted.append

        loaded = self._req("session/load", {"sessionId": sid})
        self.assertIn("result", loaded)
        update = next(
            message["params"] for message in emitted
            if message.get("method") == "session/update"
            and message["params"].get("updateType") == "todo"
        )
        self.assertEqual(update["todos"], [{
            "id": "7",
            "content": "Review protocol",
            "status": "in_progress",
            "parent": "6",
            "updatedAt": "2026-11-29T00:00:00Z",
        }])

    def test_structured_todo_plan_and_mode_updates_use_protocol_shape(self) -> None:
        sid = self._req("session/new", {"cwd": str(self.ws)})["result"]["sessionId"]
        emitted: list[dict] = []
        self.server._emit = emitted.append

        def execute_task(task_id, stream_callback=None, tool_callback=None):
            tool_callback(
                "complete",
                "todo",
                {
                    "ok": True,
                    "todos": [
                        {
                            "id": 1,
                            "content": "Inspect bridge",
                            "status": "in_progress",
                            "updated_at": "2026-11-29T00:00:00Z",
                        }
                    ],
                },
            )
            tool_callback(
                "complete",
                "write_plan",
                {
                    "ok": True,
                    "plan": {
                        "path": ".hex/plans/bridge.md",
                        "title": "Bridge",
                        "markdown": "# Bridge",
                    },
                },
            )
            return {"status": "SUCCEEDED", "payload": {"result": "Plan ready"}}

        self.orch.execute_task = execute_task
        self._req("session/command", {"sessionId": sid, "command": "/plan"})
        result = self._req("session/prompt", {"sessionId": sid, "prompt": "design bridge"})
        self.assertIn("result", result)

        updates = [message["params"] for message in emitted if message.get("method") == "session/update"]
        mode_update = next(item for item in updates if item["updateType"] == "mode")
        self.assertEqual(mode_update["mode"], "plan")
        todo_update = next(item for item in updates if item["updateType"] == "todo")
        self.assertEqual(todo_update["todos"][0]["id"], "1")
        self.assertEqual(todo_update["todos"][0]["updatedAt"], "2026-11-29T00:00:00Z")
        plan_update = next(item for item in updates if item["updateType"] == "plan")
        self.assertEqual(plan_update["plan"]["path"], ".hex/plans/bridge.md")
        self.assertEqual(plan_update["plan"]["markdown"], "# Bridge")

    def test_prompt_forwards_and_updates_session_mode(self) -> None:
        sid = self._req("session/new", {"cwd": str(self.ws)})["result"]["sessionId"]
        self._req("session/command", {"sessionId": sid, "command": "/plan"})

        res1 = self._req("session/prompt", {"sessionId": sid, "prompt": "design schema"})
        self.assertIn("result", res1)
        self.assertEqual(self.orch.requests[0].constraints["mode"], "plan")
        self.assertEqual(self.orch.requests[0].mode, "plan")

        res2 = self._req(
            "session/prompt",
            {"sessionId": sid, "prompt": "implement", "mode": "code"},
        )
        self.assertIn("result", res2)
        self.assertEqual(self.orch.requests[1].constraints["mode"], "code")
        self.assertEqual(self.orch.requests[1].mode, "code")
        self.assertEqual(self.server.sessions[sid].mode, "code")

        bad = self._req(
            "session/prompt",
            {"sessionId": sid, "prompt": "bad", "mode": "invalid"},
        )
        self.assertIn("error", bad)


if __name__ == "__main__":
    unittest.main()
