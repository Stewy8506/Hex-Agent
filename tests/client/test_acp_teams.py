"""ACP Teams lifecycle and event contract."""

from __future__ import annotations

import asyncio
import concurrent.futures
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from harness_core.client.acp import _SUPPORTED_METHODS, ACPServer


class _Runtime:
    project_session_id = "proj_team"
    team_id = "team_1"

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root.resolve()
        self.stopped = False
        self.running = True
        self.start_count = 0
        self.flushed = False
        self.turns = []

    async def start(self):
        self.start_count += 1
        self.running = True
        return self.status()

    async def stop(self):
        self.stopped = True
        self.running = False

    async def handoff(self, target_device_id):
        self.handoff_target = target_device_id
        return self.status()

    async def flush(self):
        self.flushed = True
        return {"delivered": 0, "queued": 0}

    async def disconnect(self, device_id):
        return {"disconnected": True, "device_record_id": device_id}

    def __call__(self, turn):
        self.turns.append(turn)
        return {"status": "queued"}

    def status(self):
        return {"running": self.running, "project_session_id": self.project_session_id}

    def approval_status(self):
        return {"incoming": [], "outgoing": [], "local_device_id": "device-test", "local_role": "developer"}

    async def respond_approval(self, request_id, decision):
        return {"accepted": True, "request_id": request_id, "decision": decision}


class _Broker:
    def submit(self, factory):
        future = concurrent.futures.Future()
        try:
            future.set_result(asyncio.run(factory()))
        except BaseException as exc:
            future.set_exception(exc)
        return future

    def run_with_peer(self, peer, operation, *, transport="auto", timeout=None):
        session = _VaultPeerSession()
        return asyncio.run(operation(session))


class _VaultPeerSession:
    """In-memory peer session speaking the key-vault push protocol."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = [{"ok": True, "imported": ["openai"]}]

    async def send(self, frame: bytes) -> None:
        from cloud.key_vault import decode_frame

        self.sent.append(decode_frame(frame))

    async def receive(self) -> bytes:
        from cloud.key_vault import encode_frame

        return encode_frame(self.replies.pop(0))


class ACPTeamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orchestrator = SimpleNamespace(ledger=object(), team_turn_hook=None)
        self.server = ACPServer(orchestrator=self.orchestrator, workspace_root=self.tmp.name)
        self.runtime = _Runtime(Path(self.tmp.name))
        self.broker = _Broker()

    def tearDown(self) -> None:
        self.server._team_stop({})
        self.tmp.cleanup()

    def test_start_status_flush_disconnect_and_stop(self) -> None:
        self.server._signal_start = lambda: {"running": True}
        self.server._ensure_transport_broker = lambda: self.broker
        with patch("cloud.team_runtime.TeamRuntime.create", new=AsyncMock(return_value=self.runtime)):
            result = self.server.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "team/start",
                "params": {"team_id": "team_1", "project_session_id": "proj_team"},
            })
        self.assertEqual(result["result"]["running"], True)
        self.assertEqual(self.orchestrator.team_turn_hook, self.server._dispatch_team_turn)
        self.assertIn("team/start", _SUPPORTED_METHODS)
        self.assertEqual(self.server._team_flush({"project_session_id": "proj_team"}),
                         {"delivered": 0, "queued": 0})
        self.assertTrue(self.runtime.flushed)
        self.server._transport_broker = self.broker
        self.assertTrue(self.server._team_disconnect({
            "project_session_id": "proj_team", "device_record_id": "dev_peer"
        })["disconnected"])
        self.assertEqual(self.server._team_stop({"project_session_id": "proj_team"}), {"stopped": 1})
        self.assertTrue(self.runtime.stopped)
        self.assertIsNone(self.orchestrator.team_turn_hook)

    def test_start_recovers_an_existing_failed_closed_runtime(self) -> None:
        self.runtime.running = False
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._signal_start = lambda: {"running": True}
        self.server._ensure_transport_broker = lambda: self.broker

        self.assertFalse(self.server._team_status({})["running"])
        with self.assertRaisesRegex(ValueError, "not running"):
            self.server._team_prompt_session(
                {"project_session_id": self.runtime.project_session_id}, Path(self.tmp.name)
            )
        result = self.server._team_start({
            "team_id": "team_1", "project_session_id": "proj_team"
        })

        self.assertTrue(result["running"])
        self.assertEqual(self.runtime.start_count, 1)
        with self.assertRaisesRegex(ValueError, "different team"):
            self.server._team_start({
                "team_id": "team_other", "project_session_id": "proj_team"
            })

    def test_turn_hook_routes_by_task_session_and_rejects_ambiguity(self) -> None:
        other = _Runtime(Path(self.tmp.name))
        other.project_session_id = "proj_other"
        self.server._team_runtimes = {
            self.runtime.project_session_id: self.runtime,
            other.project_session_id: other,
        }
        self.server._select_team_hook()
        self.orchestrator.ledger = SimpleNamespace(
            get_task=lambda _task_id: {
                "constraints": {
                    "team_project_session_id": other.project_session_id,
                    "workspace_root": self.tmp.name,
                }
            }
        )
        turn = SimpleNamespace(task_id="task_1")

        result = self.orchestrator.team_turn_hook(turn)

        self.assertEqual(result, {"status": "queued"})
        self.assertEqual(other.turns, [turn])
        self.assertEqual(self.runtime.turns, [])
        self.orchestrator.ledger.get_task = lambda _task_id: {
            "constraints": {"workspace_root": self.tmp.name}
        }
        with self.assertRaisesRegex(ValueError, "required"):
            self.orchestrator.team_turn_hook(turn)
        self.orchestrator.ledger.get_task = lambda _task_id: {
            "constraints": {
                "team_project_session_id": other.project_session_id,
                "workspace_root": str(Path(self.tmp.name) / "other"),
            }
        }
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.orchestrator.team_turn_hook(turn)

    def test_prompt_session_must_match_a_running_team_workspace(self) -> None:
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        workspace = Path(self.tmp.name)

        self.assertIsNone(self.server._team_prompt_session({}, workspace))
        self.assertEqual(
            self.server._team_prompt_session(
                {"project_session_id": self.runtime.project_session_id}, workspace
            ),
            self.runtime.project_session_id,
        )
        with self.assertRaisesRegex(ValueError, "non-empty"):
            self.server._team_prompt_session({"project_session_id": ""}, workspace)
        with self.assertRaisesRegex(ValueError, "different workspace"):
            self.server._team_prompt_session(
                {"project_session_id": self.runtime.project_session_id},
                workspace / "other",
            )

    def test_handoff_uses_an_explicit_target_and_running_session(self) -> None:
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._ensure_transport_broker = lambda: self.broker
        result = self.server.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "team/handoff",
            "params": {
                "project_session_id": "proj_team", "target_device_id": "dev_peer"
            },
        })
        self.assertEqual(result["result"]["project_session_id"], "proj_team")
        self.assertEqual(self.runtime.handoff_target, "dev_peer")
        self.assertIn("team/handoff", _SUPPORTED_METHODS)
        for params in (
            {"project_session_id": "proj_team"},
            {"project_session_id": "proj_team", "target_device_id": ""},
            {"project_session_id": "missing", "target_device_id": "dev_peer"},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.server.handle_request({
                    "jsonrpc": "2.0", "id": 2, "method": "team/handoff",
                    "params": params,
                })["error"]["code"], -32602)

    def test_fastlane_controls_use_explicit_session_and_typed_parameters(self) -> None:
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._ensure_transport_broker = lambda: self.broker
        event = {"event_id": "event_1", "kind": "INTENT_CLAIM"}
        self.runtime.activity_status = Mock(return_value={"recent": [event]})
        self.runtime.claim_scope = AsyncMock(return_value={"accepted": True, "event": event})
        self.runtime.release_scope = AsyncMock(return_value={"accepted": True})
        self.runtime.renew_scope = AsyncMock(return_value={"accepted": True, "event": event})
        self.runtime.blackboard_note = AsyncMock(return_value={"accepted": True})
        self.runtime.contract_change = AsyncMock(return_value={"accepted": True})
        self.runtime.ask_peer = AsyncMock(return_value={
            "accepted": True, "request_id": "a" * 32,
            "device_record_id": "dev_peer", "answer": "Canonical parser",
            "cached": True, "shared": True,
        })

        def request(method: str, **params: Any):
            return self.server.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": method,
                "params": {"project_session_id": "proj_team", **params},
            })

        self.assertEqual(request("team/activity/status", limit=10)["result"], {"recent": [event]})
        self.runtime.activity_status.assert_called_once_with(limit=10)
        self.assertTrue(request(
            "team/scope/claim", task_id="task_1", paths=["src/api.py"],
            symbols=["parse"], ttl_seconds=30, claim_id="claim_1",
        )["result"]["accepted"])
        self.runtime.claim_scope.assert_awaited_once_with(
            "task_1", paths=["src/api.py"], symbols=["parse"],
            ttl_seconds=30, claim_id="claim_1", summary=None,
        )
        self.assertTrue(request(
            "team/scope/renew", task_id="task_1", claim_id="claim_1", ttl_seconds=60,
        )["result"]["accepted"])
        self.runtime.renew_scope.assert_awaited_once_with(
            "task_1", "claim_1", ttl_seconds=60, summary=None,
        )
        self.assertTrue(request(
            "team/scope/release", task_id="task_1", claim_id="claim_1",
        )["result"]["accepted"])
        self.runtime.release_scope.assert_awaited_once_with(
            "task_1", "claim_1", paths=None, symbols=None,
        )
        self.assertTrue(request(
            "team/blackboard/note", body="Keep APIs stable", task_id="task_1", pinned=True,
        )["result"]["accepted"])
        self.runtime.blackboard_note.assert_awaited_once_with(
            "Keep APIs stable", task_id="task_1", pinned=True,
        )
        self.assertTrue(request(
            "team/contract/change", task_id="task_1", path="src/api.py",
            symbol="parse", before="parse(text)", after="parse(text, strict=False)",
        )["result"]["accepted"])
        self.runtime.contract_change.assert_awaited_once_with(
            "task_1", path="src/api.py", symbol="parse",
            before="parse(text)", after="parse(text, strict=False)",
        )
        self.assertTrue(request(
            "team/peer/query", device_record_id="dev_peer",
            question="Which parser?", task_id="task_1",
        )["result"]["cached"])
        self.runtime.ask_peer.assert_awaited_once_with(
            "dev_peer", "Which parser?", "task_1",
        )

    def test_fastlane_controls_reject_malformed_boundary_input(self) -> None:
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._ensure_transport_broker = lambda: self.broker
        self.runtime.claim_scope = AsyncMock()
        self.runtime.blackboard_note = AsyncMock()

        malformed = (
            ("team/scope/claim", {"task_id": "task_1", "paths": "src/api.py"}),
            ("team/scope/claim", {"task_id": "task_1", "ttl_seconds": True}),
            ("team/scope/renew", {"task_id": "task_1", "claim_id": "claim_1", "ttl_seconds": 301}),
            ("team/blackboard/note", {"body": "note", "pinned": "true"}),
            ("team/activity/status", {"limit": 0}),
            ("team/peer/query", {"device_record_id": "dev_peer", "question": "q\x00", "task_id": "task_1"}),
        )
        for method, params in malformed:
            with self.subTest(method=method, params=params):
                result = self.server.handle_request({
                    "jsonrpc": "2.0", "id": 1, "method": method,
                    "params": {"project_session_id": "proj_team", **params},
                })
                self.assertEqual(result["error"]["code"], -32602)
        self.runtime.claim_scope.assert_not_awaited()
        self.runtime.blackboard_note.assert_not_awaited()

    def test_approval_controls_require_typed_one_time_decisions(self) -> None:
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._ensure_transport_broker = lambda: self.broker
        status = self.server.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "team/approval/status",
            "params": {"project_session_id": "proj_team"},
        })
        self.assertEqual(status["result"]["local_role"], "developer")
        result = self.server.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "team/approval/respond",
            "params": {
                "project_session_id": "proj_team", "request_id": "approval_1",
                "decision": "APPROVE",
            },
        })
        self.assertTrue(result["result"]["accepted"])
        for decision in ("allow", "", True):
            with self.subTest(decision=decision):
                response = self.server.handle_request({
                    "jsonrpc": "2.0", "id": 3, "method": "team/approval/respond",
                    "params": {
                        "project_session_id": "proj_team", "request_id": "approval_1",
                        "decision": decision,
                    },
                })
                self.assertEqual(response["error"]["code"], -32602)

    def test_runtime_events_are_public_cloud_events(self) -> None:
        captured = []
        self.server._emit = captured.append
        callback = None

        async def create(**kwargs):
            nonlocal callback
            callback = kwargs["on_event"]
            return self.runtime

        self.server._signal_start = lambda: {"running": True}
        self.server._ensure_transport_broker = lambda: self.broker
        with patch("cloud.team_runtime.TeamRuntime.create", new=create):
            self.server._team_start({"team_id": "team_1", "project_session_id": "proj_team"})
        callback({"kind": "team/turn_committed", "turn_seq": 1, "project_session_id": "proj_team"})
        self.assertEqual(captured, [{
            "jsonrpc": "2.0", "method": "cloud/event",
            "params": {"kind": "team/turn_committed", "project_session_id": "proj_team", "turn_seq": 1},
        }])


    def test_team_hooks_attach_and_detach_with_the_session(self) -> None:
        self.orchestrator.team_presence_hook = None
        gateway = SimpleNamespace(peer_activity_advisor=None, team_ask_peer_provider=None)
        self.orchestrator.gateway = gateway
        self.server._signal_start = lambda: {"running": True}
        self.server._ensure_transport_broker = lambda: self.broker
        self.server._transport_broker = self.broker
        with patch("cloud.team_runtime.TeamRuntime.create", new=AsyncMock(return_value=self.runtime)):
            self.server.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "team/start",
                "params": {"team_id": "team_1", "project_session_id": "proj_team"},
            })
        self.assertEqual(
            self.orchestrator.team_presence_hook, self.server._dispatch_team_presence,
        )
        self.assertEqual(gateway.peer_activity_advisor, self.server._team_peer_advisor)
        self.assertEqual(gateway.team_ask_peer_provider, self.server._dispatch_team_ask_peer)
        self.server._team_stop({})
        self.assertIsNone(self.orchestrator.team_presence_hook)
        self.assertIsNone(gateway.peer_activity_advisor)
        self.assertIsNone(gateway.team_ask_peer_provider)

    def test_presence_dispatch_maps_states_and_skips_unknown_or_stopped(self) -> None:
        self.orchestrator.ledger = SimpleNamespace(get_task=lambda _task_id: None)
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._transport_broker = self.broker
        self.runtime.peer_state = AsyncMock(return_value={"accepted": True})

        self.server._dispatch_team_presence("task_1", "RUNNING")
        self.runtime.peer_state.assert_awaited_once_with("RUNNING")
        self.server._dispatch_team_presence("task_1", "VERIFYING")
        self.runtime.peer_state.assert_awaited_with("VERIFYING")
        self.server._dispatch_team_presence("task_1", "NOT_A_STATE")
        self.runtime.peer_state.assert_awaited_with("VERIFYING")
        self.runtime.running = False
        self.server._dispatch_team_presence("task_1", "SUCCEEDED")
        self.runtime.peer_state.assert_awaited_with("VERIFYING")

    def test_task_queue_and_replication_methods_route_to_the_runtime(self) -> None:
        self.server._team_runtimes = {self.runtime.project_session_id: self.runtime}
        self.server._ensure_transport_broker = lambda: self.broker
        self.runtime.offer_task = AsyncMock(return_value={"accepted": True})
        self.runtime.claim_task = AsyncMock(return_value={
            "task_id": "task_1", "claim_id": "claim_1", "state": "claimed",
        })
        self.runtime.claim_next_task = AsyncMock(return_value={
            "task_id": "task_2", "claim_id": "claim_2", "state": "claimed",
        })
        offer = {"event": {"event_id": "ev_1", "data": {"task_id": "task_1", "state": "open"}}}
        self.runtime.offered_tasks = Mock(return_value=[offer])
        self.runtime.check_and_report_conflicts = AsyncMock(
            return_value={"checked": True, "conflicts": 0}
        )
        self.runtime.replication = SimpleNamespace(
            doctor_report=Mock(return_value={"sessions": {"proj_team": {}}}),
            retention_prune=Mock(return_value={"removed_turn_records": 2}),
        )

        def request(method: str, **params: Any):
            return self.server.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": method,
                "params": {"project_session_id": "proj_team", **params},
            })

        self.assertTrue(request(
            "team/task/offer", task_id="task_1", goal="Rewrite the parser",
            paths=["src/parser.py"],
        )["result"]["accepted"])
        self.runtime.offer_task.assert_awaited_once_with(
            "task_1", "Rewrite the parser", paths=["src/parser.py"], symbols=None,
        )
        self.assertEqual(request("team/task/claim", task_id="task_1")["result"]["claim_id"], "claim_1")
        self.runtime.claim_task.assert_awaited_once_with("task_1", paths=None, symbols=None)
        self.assertEqual(request("team/task/claim")["result"]["task_id"], "task_2")
        self.runtime.claim_next_task.assert_awaited_once_with(paths=None, symbols=None)
        self.assertEqual(request("team/task/list", limit=5)["result"]["offers"], [offer])
        self.runtime.offered_tasks.assert_called_once_with(limit=5)
        self.assertEqual(request("team/conflict/report")["result"], {"checked": True, "conflicts": 0})
        self.assertEqual(request("team/replication/doctor")["result"], {"sessions": {"proj_team": {}}})
        self.runtime.replication.doctor_report.assert_called_once_with(deep=False)
        self.assertEqual(
            request("team/replication/prune", max_turns=10)["result"]["removed_turn_records"], 2,
        )
        self.runtime.replication.retention_prune.assert_called_once_with(max_turns=10)

        for method, params in (
            ("team/task/offer", {"task_id": "task_1", "goal": "x" * 1025}),
            ("team/task/list", {"limit": 0}),
            ("team/replication/prune", {"max_turns": 0}),
        ):
            with self.subTest(method=method):
                self.assertEqual(
                    request(method, **params)["error"]["code"], -32602,
                )

    def test_vault_status_reports_provider_ids_without_secrets(self) -> None:
        with patch("cloud.key_vault.stored_provider_ids", return_value=["openai"]), \
                patch("harness_core.storage.vault_keychain.is_keychain_available", return_value=True):
            result = self.server._vault_status({})

        self.assertEqual(result, {"providers": ["openai"], "keychain_available": True})
        self.assertNotIn("keys", result)

    def test_vault_push_sends_hello_payload_and_consumes_the_ack(self) -> None:
        self.server._signal_start = lambda: {"running": True}
        self.server._ensure_transport_broker = lambda: self.broker
        self.server._cloud_account = SimpleNamespace(device_record_id=lambda: "dev_local")
        with patch("cloud.key_vault.stored_provider_ids", return_value=["openai"]), \
                patch("cloud.key_vault.get_provider_key", return_value="sk-vault-test-key"):
            result = self.server._vault_push({
                "peer_device_id": "dev_peer",
                "peer_signing_public_key": "ed25519:" + "a" * 64,
                "providers": ["openai"],
            })

        self.assertEqual(result["pushed"], ["openai"])
        self.assertEqual(result["peer_device_record_id"], "dev_peer")
        self.assertEqual(result["imported"], ["openai"])

    def test_vault_push_rejects_unknown_providers_and_empty_vaults(self) -> None:
        self.server._signal_start = lambda: {"running": True}
        self.server._ensure_transport_broker = lambda: self.broker
        self.server._cloud_account = SimpleNamespace(device_record_id=lambda: "dev_local")
        with self.assertRaises(ValueError):
            self.server._vault_push({
                "peer_device_id": "dev_peer",
                "peer_signing_public_key": "ed25519:" + "a" * 64,
                "providers": [],
            })
        with patch("cloud.key_vault.get_provider_key", return_value=None):
            with self.assertRaises(Exception):
                self.server._vault_push({
                    "peer_device_id": "dev_peer",
                    "peer_signing_public_key": "ed25519:" + "a" * 64,
                    "providers": ["openai"],
                })


if __name__ == "__main__":
    unittest.main()
