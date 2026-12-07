"""Phase 1 regression probes: KV-cache prefix stability and end-to-end resume durability."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness_core.client.acp import ACPServer
from harness_core.cognition.context_compressor import CompactionConfig, ContextCompactor
from harness_core.cognition.memory import MemorySnapshot
from harness_core.cognition.prompt_builder import PromptBuilder
from harness_core.core.models import TaskState, TaskSubmitRequest
from harness_core.core.orchestrator import HarnessOrchestrator
from harness_core.core.react_loop import ReActConfig, ReActLoop
from harness_core.providers.cloud_provider import CloudModelProvider


class TestPromptPrefixCacheStability(unittest.TestCase):
    """Slots #1-#5 stable prefix must stay byte-identical across turns and session reloads."""

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir(parents=True)
        (self.ws / ".hex").mkdir(parents=True)
        (self.ws / "AGENTS.md").write_text("Follow minimal diffs.\n", encoding="utf-8")
        (self.ws / ".hex" / "MEMORY.md").write_text("Remember: core uses CoW.\n", encoding="utf-8")

    def test_system_prompt_prefix_remains_stable_across_turns_and_skills_changes(self) -> None:
        MemorySnapshot.reset_session_snapshot("sess_cache_probe")
        pb = PromptBuilder()

        turn1 = pb.build_system_prompt(
            workspace_root=self.ws,
            mode="agent",
            session_id="sess_cache_probe",
            surface="acp",
            extra_rules="skill_A context",
        )
        # Mutating MEMORY.md mid-session must not invalidate the Turn-0 frozen snapshot.
        (self.ws / ".hex" / "MEMORY.md").write_text("Mutated mid-session memory!\n", encoding="utf-8")
        turn2 = pb.build_system_prompt(
            workspace_root=self.ws,
            mode="agent",
            session_id="sess_cache_probe",
            surface="acp",
            extra_rules="skill_B context",
        )

        prefix1 = turn1.split("<extra-context>")[0]
        prefix2 = turn2.split("<extra-context>")[0]
        self.assertEqual(prefix1, prefix2)
        self.assertIn("Remember: core uses CoW.", prefix1)
        self.assertNotIn("Mutated mid-session memory!", prefix2)


class TestEndToEndMultiTurnAcpResume(unittest.TestCase):
    """Verify full ACP multi-tool rate-limit -> restart -> resume recovery keeps original context."""

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir(parents=True)
        (self.ws / ".hex").mkdir(parents=True)
        self.orch = HarnessOrchestrator(self.ws / ".hex" / "data", default_workspace=self.ws)
        self.addCleanup(self.orch.shutdown)

    def test_rate_limited_multi_tool_session_recovers_original_task_after_restart(self) -> None:
        captured_requests: list[list[dict]] = []
        def scripted_transport(url: str, headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
            payload = json.loads(body.decode("utf-8"))
            msgs = list(payload.get("messages") or [])
            last_content = str(msgs[-1].get("content", "")) if msgs else ""
            if "title" in last_content.lower() or "generate a 3 to 5 word title" in str(msgs[0].get("content", "")).lower():
                return 200, json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": '{"title": "Audit Harness"}'}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5},
                }).encode("utf-8")
            captured_requests.append(msgs)
            if last_content in ("Audit Harness vs Hermes", "Continue"):
                return 429, b'{"error":{"message":"class_rate_limit: rate limited"}}'
            return 200, json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "<finish>Picked up original task.</finish>"}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 12},
            }).encode("utf-8")

        provider = CloudModelProvider(
            provider_type="custom",
            model_id="gpt-6-luna",
            api_key="test-key",
            base_url="http://localhost:8000/v1",
            http_transport=scripted_transport,
        )
        self.orch.router.cloud_provider = provider
        self.orch.router.profile = "cloud"

        server1 = ACPServer(orchestrator=self.orch, workspace_root=self.ws)
        server1._emit = lambda _obj: None
        sid = server1.handle_request({"id": 1, "method": "session/new", "params": {"cwd": str(self.ws)}})["result"]["sessionId"]

        with patch.object(ReActLoop, "_is_transient_error", return_value=False):
            r0 = server1.handle_request({
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": "Audit Harness vs Hermes"},
            })["result"]
            self.assertEqual(r0["status"], "failed")

            # Seed 22 synthetic tool events onto turn 0 and 15 onto turn 1 to force multi-tool turns.
            hist = list(server1.sessions[sid].history)
            hist[0]["tool_calls"] = [
                {"tool": "read_file", "event": "complete", "payload": {"path": f"f{i}.py"}}
                for i in range(22)
            ]
            server1.sessions[sid].history.delete_all()
            server1.sessions[sid].history.migrate(hist)

            r1 = server1.handle_request({
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": "Continue"},
            })["result"]
            self.assertEqual(r1["status"], "failed")

            hist = list(server1.sessions[sid].history)
            hist[1]["tool_calls"] = [
                {"tool": "search_files", "event": "complete", "payload": {"path": f"s{i}.py"}}
                for i in range(15)
            ]
            server1.sessions[sid].history.delete_all()
            server1.sessions[sid].history.migrate(hist)

        # Simulate server restart + session/load + resumed follow-up prompt.
        orch2 = HarnessOrchestrator(self.ws / ".hex" / "data", default_workspace=self.ws)
        self.addCleanup(orch2.shutdown)
        orch2.router.cloud_provider = provider
        orch2.router.profile = "cloud"
        server2 = ACPServer(orchestrator=orch2, workspace_root=self.ws)
        server2._emit = lambda _obj: None
        loaded = server2.handle_request({"id": 4, "method": "session/load", "params": {"sessionId": sid}})["result"]
        self.assertEqual(loaded["historyCount"], 2)

        r2 = server2.handle_request({
            "id": 5,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": "Try again?"},
        })["result"]
        self.assertEqual(r2["status"], "completed")
        self.assertIn("Picked up original task.", r2["content"][0]["text"])

        resumed_wire_text = "\n".join(str(m.get("content", "")) for m in captured_requests[-1])
        self.assertIn("Audit Harness vs Hermes", resumed_wire_text)
        self.assertIn("Continue", resumed_wire_text)
        self.assertIn("Try again?", resumed_wire_text)


class TestCompactionResumeEndToEndProbe(unittest.TestCase):
    """Exercise durable mid-loop compaction + resume_task preserving post-cut observations."""

    def test_midloop_compaction_and_resume_preserve_latest_observation(self) -> None:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = Path(tmp.name) / "ws"
        ws.mkdir(parents=True)
        orch = HarnessOrchestrator(ws / ".hex" / "data", default_workspace=ws)
        self.addCleanup(orch.shutdown)

        task = orch.ledger.create_task(TaskSubmitRequest(
            goal="Inspect project thoroughly",
            execution_mode="react_loop",
            workspace_root=str(ws),
        ))
        tid = task["task_id"]
        orch.ledger.transition_task(tid, TaskState.VALIDATING, reason_code="TEST")
        orch.ledger.transition_task(tid, TaskState.RUNNING, reason_code="TEST")

        orch.ledger.record_dialogue_turn(tid, 0, "user", "Inspect project thoroughly")
        orch.ledger.record_dialogue_turn(tid, 1, "assistant", "Step 1 done " * 120)
        orch.ledger.record_dialogue_turn(
            tid, 1, "tool", "old output " * 120, metadata={"tool": "read_file", "call_id": "c1"}
        )
        orch.ledger.save_compaction_checkpoint(tid, summary_text="Compacted early turns", cut_turn_index=1)
        orch.ledger.record_dialogue_turn(
            tid, 2, "tool", "kept post-cut finding", metadata={"tool": "search_files", "call_id": "c2"}
        )

        seen_msgs: list[list[dict]] = []
        compactor = ContextCompactor(CompactionConfig(max_context_tokens=4000, trigger_threshold=0.8))

        def fake_exec(**kwargs):
            seen_msgs.append(list(kwargs.get("messages") or []))
            return (
                SimpleNamespace(tier="tier2_cloud_reasoner", provider="custom", model_id="m"),
                SimpleNamespace(text="<finish>Resumed cleanly</finish>", tool_calls=None),
            )

        orch.router.cloud_provider = SimpleNamespace(is_available=lambda: True)
        with patch.object(orch.router, "execute_routed_request", side_effect=fake_exec), \
             patch.object(orch.router, "get_context_compactor", return_value=compactor):
            res = orch.resume_task(tid)

        self.assertTrue(res["success"])
        self.assertTrue(seen_msgs)
        joined = "\n".join(str(m.get("content", "")) for m in seen_msgs[0])
        self.assertIn("Compacted early turns", joined)
        self.assertIn("kept post-cut finding", joined)
        self.assertNotIn("old output", joined)


if __name__ == "__main__":
    unittest.main()
