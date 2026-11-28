"""Production team runtime authorization, publication, failover, and recovery."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cloud.p2p_transport import InMemoryNetwork, PeerAddress, PeerIdentity
from cloud.team_mesh import SignedTurnCommitBundle
from cloud.team_outbox import VerifiedTeamTurn
from cloud.team_presence import (
    PeerActivityAdvisor,
    peer_state_for_task_state,
    render_peer_activity_block,
)
from cloud.team_runtime import TeamRuntime, TeamRuntimeError
from cloud.team_transport import TeamTransportError
from cloud.updater import canonical_json_bytes, verify_signed_envelope
from harness_core.core.models import TaskSubmitRequest
from harness_core.storage.cow import compute_tree_sha
from harness_core.storage.db import LedgerStore


class _ControlPlane:
    def __init__(self, identities: list[PeerIdentity]) -> None:
        self._private = Ed25519PrivateKey.generate()
        self.public_key_hex = self._private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ).hex()
        self.key_id = hashlib.sha256(bytes.fromhex(self.public_key_hex)).hexdigest()[:16]
        self.previous_keys: list[tuple[str, str, float]] = []
        self.identities = {identity.device_id: identity for identity in identities}
        self.primary = identities[0].device_id
        self.epoch = 1
        self.sequence = 0
        self.receipts: dict[int, dict[str, Any]] = {}
        self.commits: list[SignedTurnCommitBundle] = []

    def _envelope(self, payload: dict[str, Any]) -> dict[str, Any]:
        signature = base64.urlsafe_b64encode(
            self._private.sign(canonical_json_bytes(payload))
        ).rstrip(b"=").decode("ascii")
        return {
            "payload": payload,
            "signature": f"ed25519:{signature}",
            "key_id": self.key_id,
            "etag": "test",
        }

    def public_key_document(self) -> dict[str, Any]:
        return {
            "algorithm": "ed25519",
            "public_key": self.public_key_hex,
            "key_id": self.key_id,
            "previous_keys": [
                {
                    "algorithm": "ed25519",
                    "public_key": public_key,
                    "key_id": key_id,
                    "valid_until": valid_until,
                }
                for public_key, key_id, valid_until in self.previous_keys
            ],
        }

    def rotate(self) -> None:
        self.previous_keys = [(
            self.public_key_hex,
            self.key_id,
            time.time() + 3600,
        )]
        self._private = Ed25519PrivateKey.generate()
        self.public_key_hex = self._private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ).hex()
        self.key_id = hashlib.sha256(bytes.fromhex(self.public_key_hex)).hexdigest()[:16]

    def lease(self) -> dict[str, Any]:
        return self._envelope({
            "project_session_id": "proj_runtime",
            "team_id": "team_runtime",
            "host_epoch": self.epoch,
            "primary_device_record_id": self.primary,
            "last_committed_turn_seq": self.sequence,
            "updated_at": "2026-11-28T00:00:00Z",
        })

    def roster(self) -> list[dict[str, Any]]:
        records = []
        for index, identity in enumerate(self.identities.values()):
            records.append({
                "device_record_id": identity.device_id,
                "user_id": f"user_{index}",
                "role": "observer" if identity.device_id == "dev_observer" else "developer",
                "device_pubkey": identity.signing_public_key,
                "host_eligible": 0 if identity.device_id == "dev_observer" else 1,
                "trust_state": "trusted",
                "last_seen_at": "2026-11-28T00:00:00Z",
            })
        return records

    def failover(self, primary: str) -> None:
        self.primary = primary
        self.epoch += 1


class _Account:
    def __init__(self, control: _ControlPlane) -> None:
        self.control = control

    def peer_identity(self) -> PeerIdentity:
        raise AssertionError("Tests construct runtimes with an explicit local identity.")

    def server_public_key(self) -> str:
        return self.control.public_key_hex

    def server_public_key_document(self) -> dict[str, Any]:
        return copy.deepcopy(self.control.public_key_document())

    def list_team_devices(self, _team_id: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self.control.roster())

    def get_session_lease(self, _session_id: str) -> dict[str, Any]:
        return self.control.lease()

    def failover_project_session(
        self, _session_id: str, *, target_device_id: str
    ) -> dict[str, Any]:
        if target_device_id not in self.control.identities:
            raise ValueError("Unknown handoff target.")
        self.control.failover(target_device_id)
        return self.control.lease()

    def commit_session_turn(
        self,
        _session_id: str,
        coordinator_device_id: str,
        signed_bundle: dict[str, Any],
    ) -> dict[str, Any]:
        signed = SignedTurnCommitBundle.from_dict(signed_bundle)
        if coordinator_device_id != self.control.primary:
            raise ValueError("Stale Coordinator.")
        author_key = self.control.identities[signed.author_device_record_id].signing_public_key
        if not signed.verify(author_key):
            raise ValueError("Invalid author signature.")
        bundle = signed.bundle
        if bundle.host_epoch != self.control.epoch:
            raise ValueError("Stale epoch.")
        existing = self.control.receipts.get(bundle.turn_seq)
        if existing is not None:
            if existing["payload"]["bundle_digest"] != bundle.compute_digest():
                raise ValueError("Conflicting sequence reuse.")
            return existing
        if bundle.turn_seq != self.control.sequence + 1:
            raise ValueError("Non-contiguous sequence.")
        self.control.sequence = bundle.turn_seq
        self.control.commits.append(signed)
        receipt = self.control._envelope({
            "project_session_id": bundle.project_session_id,
            "host_epoch": bundle.host_epoch,
            "primary_device_record_id": coordinator_device_id,
            "author_device_record_id": signed.author_device_record_id,
            "turn_seq": bundle.turn_seq,
            "bundle_digest": bundle.compute_digest(),
            "proof_merkle_root": bundle.proof_merkle_root,
            "committed_at": "2026-11-28T00:00:00Z",
        })
        self.control.receipts[bundle.turn_seq] = receipt
        return receipt


class TeamRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.host = PeerIdentity.generate("dev_host")
        self.replica = PeerIdentity.generate("dev_replica")
        self.catchup = PeerIdentity.generate("dev_catchup")
        self.observer = PeerIdentity.generate("dev_observer")
        self.control = _ControlPlane([self.host, self.replica, self.catchup, self.observer])
        self.account = _Account(self.control)
        self.ledgers: dict[str, LedgerStore] = {}
        self.runtimes: list[TeamRuntime] = []
        self.serve_tasks: list[asyncio.Task[Any]] = []

    async def asyncTearDown(self) -> None:
        for task in self.serve_tasks:
            task.cancel()
        await asyncio.gather(*self.serve_tasks, return_exceptions=True)
        for runtime in reversed(self.runtimes):
            await runtime.stop()
        for ledger in self.ledgers.values():
            ledger.close()
        self.tmp.cleanup()

    def _workspace(self, name: str, *, value: int = 1) -> Path:
        workspace = self.root / name
        workspace.mkdir()
        (workspace / "app.py").write_text(f"value = {value}\n", encoding="utf-8")
        (workspace / ".env").write_text(f"{name.upper()}_SECRET=local-only\n", encoding="utf-8")
        return workspace

    def _ledger(self, name: str) -> LedgerStore:
        ledger = LedgerStore(self.root / f"{name}.db")
        self.ledgers[name] = ledger
        return ledger

    async def _runtime(
        self,
        identity: PeerIdentity,
        name: str,
        *,
        workspace: Path | None = None,
        data_dir: Path | None = None,
        ledger: LedgerStore | None = None,
        query_provider: Any = None,
        approval_timeout: float = 60.0,
    ) -> TeamRuntime:
        workspace = workspace or self._workspace(f"{name}-workspace")
        ledger = ledger or self._ledger(name)
        runtime = await TeamRuntime.create(
            account=self.account,
            signer=identity,
            team_id="team_runtime",
            project_session_id="proj_runtime",
            workspace_root=workspace,
            data_dir=data_dir or self.root / f"{name}-data",
            ledger=ledger,
            global_home=self.root / f"{name}-home",
            peer_query_provider=query_provider,
            approval_timeout=approval_timeout,
            maintenance_interval=60,
            lease_max_age=120,
        )
        self.runtimes.append(runtime)
        await runtime.start()
        return runtime

    async def _link(
        self, left: TeamRuntime, right: TeamRuntime
    ) -> tuple[PeerIdentity, PeerIdentity]:
        left_identity = next(
            identity for identity in (self.host, self.replica, self.catchup)
            if identity.device_id == left.local_device_id
        )
        right_identity = next(
            identity for identity in (self.host, self.replica, self.catchup)
            if identity.device_id == right.local_device_id
        )
        network = InMemoryNetwork()
        left_endpoint = network.endpoint(left_identity)
        right_endpoint = network.endpoint(right_identity)
        left_session = await left_endpoint.connect(right_endpoint)
        right_session = await right_endpoint.accept()
        left_task = asyncio.create_task(
            left.serve_session(left_session, PeerAddress(right.local_device_id, right_identity.signing_public_key))
        )
        right_task = asyncio.create_task(
            right.serve_session(right_session, PeerAddress(left.local_device_id, left_identity.signing_public_key))
        )
        self.serve_tasks.extend([left_task, right_task])
        await self._wait_for(
            lambda: any(
                peer["device_record_id"] == right.local_device_id
                for peer in left.status()["peers"]
            )
            and any(
                peer["device_record_id"] == left.local_device_id
                for peer in right.status()["peers"]
            )
        )
        return left_identity, right_identity

    def _verified_turn(
        self, runtime: TeamRuntime, name: str, *, value: int = 2
    ) -> VerifiedTeamTurn:
        base = self.root / f"{name}-base"
        head = self.root / f"{name}-head"
        base.mkdir()
        head.mkdir()
        (base / "app.py").write_text("value = 1\n", encoding="utf-8")
        (head / "app.py").write_text(f"value = {value}\n", encoding="utf-8")
        (runtime.cognition.global_home / "USER.md").write_text(
            f"Cognition from {name}\n", encoding="utf-8"
        )
        task = runtime.ledger.submit_task(TaskSubmitRequest(goal=f"verified {name} team turn"))
        runtime.ledger.record_dialogue_turn(task["task_id"], 0, "user", "private team dialogue")
        tree = compute_tree_sha(head)
        runtime.ledger.record_event(
            task["task_id"],
            "TURN_VERIFIED",
            reason_code="TEAM_TURN",
            attempt_id="att_1",
            workspace_tree_sha=tree,
            payload={"verified": True},
        )
        proof = runtime.ledger.save_proof_bundle(
            task_id=task["task_id"],
            attempt_id="att_1",
            git_diff_sha=hashlib.sha256(b"").hexdigest(),
            git_diff_text="",
            workspace_tree_sha=tree,
            runtime_digest="b" * 64,
            ast_impact={"modified_files": ["app.py"]},
            verification_results={"passed": True, "exit_code": 0},
        )
        return VerifiedTeamTurn(
            task_id=task["task_id"],
            attempt_id="att_1",
            workspace_dir=head,
            base_snapshot_path=base,
            proof=proof,
        )

    async def _wait_for(self, predicate: Any, timeout: float = 5.0) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.01)

    async def test_roster_rejects_observers_and_unenrolled_peers(self) -> None:
        runtime = await self._runtime(self.host, "auth")
        self.assertEqual(runtime.status()["roster_devices"], 4)
        network = InMemoryNetwork()
        host_endpoint = network.endpoint(self.host)
        outsider_endpoint = network.endpoint(self.observer)
        host_session = await host_endpoint.connect(outsider_endpoint)
        outsider_session = await outsider_endpoint.accept()
        try:
            with self.assertRaises(TeamRuntimeError):
                await runtime.serve_session(
                    host_session,
                    PeerAddress(self.observer.device_id, self.observer.signing_public_key),
                )
        finally:
            await host_session.close()
            await outsider_session.close()

    async def test_status_exposes_enrolled_peer_signing_keys(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)

        await self._wait_for(lambda: len(host.status()["peers"]) == 1)

        peer = host.status()["peers"][0]
        self.assertEqual(peer["device_record_id"], self.replica.device_id)
        self.assertEqual(peer["signing_public_key"], self.replica.signing_public_key)
        self.assertEqual(
            replica.status()["peers"][0]["signing_public_key"],
            self.host.signing_public_key,
        )

    async def test_invalid_lease_signature_revokes_runtime_authorization(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        invalid = self.control.lease()
        invalid["signature"] = "ed25519:" + "00" * 64
        self.control.lease = lambda: copy.deepcopy(invalid)

        with self.assertRaises(TeamRuntimeError):
            await host.refresh()

        self.assertFalse(host.status()["running"])
        self.assertEqual(host.status()["roster_devices"], 0)
        self.assertEqual(host.status()["peers"], [])
        self.assertIsNone(host._signed_lease)
        with self.assertRaises(TeamRuntimeError):
            await host.publish(self._verified_turn(host, "revoked-turn"))
        with self.assertRaises(TeamRuntimeError):
            await host.peer_state("RUNNING")
        with self.assertRaises(TeamRuntimeError):
            await host.ask_peer(self.replica.device_id, "Status?", "task_1")

    async def test_removed_local_device_fails_closed(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        roster = [record for record in self.control.roster() if record["device_record_id"] != self.host.device_id]
        self.control.roster = lambda: copy.deepcopy(roster)

        with self.assertRaises(TeamRuntimeError):
            await host.refresh()

        self.assertFalse(host.status()["running"])
        self.assertEqual(host.status()["roster_devices"], 0)
        self.assertEqual(host.status()["peers"], [])
        with self.assertRaises(TeamRuntimeError):
            host.connect(self.replica.device_id)

    async def test_malformed_roster_record_fails_closed(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        roster = self.control.roster()
        roster[0]["host_eligible"] = "1"
        self.control.roster = lambda: copy.deepcopy(roster)

        with self.assertRaises(TeamRuntimeError):
            await host.refresh()

        self.assertFalse(host.status()["running"])
        self.assertEqual(host.status()["roster_devices"], 0)
        self.assertEqual(host.status()["peers"], [])

    async def test_malformed_signed_lease_fails_closed(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        malformed = self.control._envelope({"team_id": "team_runtime"})
        self.control.lease = lambda: copy.deepcopy(malformed)

        with self.assertRaises(TeamRuntimeError):
            await host.refresh()

        self.assertFalse(host.status()["running"])
        self.assertEqual(host.status()["roster_devices"], 0)
        self.assertEqual(host.status()["peers"], [])
        self.assertIsNone(host._signed_lease)

    async def test_server_key_rotation_reconnects_and_preserves_verified_catchup(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        await host.publish(self._verified_turn(host, "before-rotation"))
        old_receipt = self.control.receipts[1]
        old_key_id = self.control.key_id
        self.control.rotate()

        await asyncio.gather(host.refresh(), replica.refresh())

        self.assertEqual(host.status()["server_key_id"], self.control.key_id)
        self.assertNotEqual(host.status()["server_key_id"], old_key_id)
        self.assertEqual(host.status()["peers"], [])
        self.assertTrue(verify_signed_envelope(old_receipt, host._server_keys))
        fresh_replica = await self._runtime(self.catchup, "post-rotation")
        await self._link(host, fresh_replica)
        await self._wait_for(lambda: fresh_replica.mesh.last_applied_turn_seq == 1)
        self.assertEqual((fresh_replica.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual(len(self.control.commits), 1)

    async def test_malformed_server_key_document_fails_closed_and_can_recover(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        original = self.account.server_public_key_document
        malformed = self.control.public_key_document()
        malformed["key_id"] = "0" * 16
        self.account.server_public_key_document = lambda: copy.deepcopy(malformed)

        with self.assertRaises(TeamRuntimeError):
            await host.refresh()

        self.assertFalse(host.status()["running"])
        self.assertEqual(host.status()["roster_devices"], 0)
        self.assertEqual(host.status()["peers"], [])
        self.account.server_public_key_document = original
        recovered = await host.start()
        self.assertTrue(recovered["running"])
        self.assertEqual(recovered["roster_devices"], 4)

    async def test_fastlane_state_and_notes_fan_out_through_the_coordinator(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)

        state = await host.peer_state("RUNNING")
        self.assertTrue(state["accepted"])
        await self._wait_for(
            lambda: any(
                event["data"]["state"] == "RUNNING"
                for event in replica.activity.peer_activity(host_epoch=1)
            )
        )

        note = await replica.blackboard_note(
            "Keep parser behavior deterministic. token=abcdefghijklmnop",
            task_id="task_1",
            pinned=True,
        )
        self.assertTrue(note["accepted"])
        await self._wait_for(lambda: bool(host.activity.blackboard()))
        self.assertEqual(host.activity.blackboard()[0]["data"]["task_id"], "task_1")
        self.assertIn("[REDACTED_SECRET]", host.activity.blackboard()[0]["data"]["body"])
        self.assertNotIn("abcdefghijklmnop", host.activity.path.read_text())
        self.assertIn("events", host.status()["activity"]["store"])

    async def test_signed_peer_approval_is_exact_bound_and_one_time(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        fingerprint = hashlib.sha256(b'{"path":"src/app.py","content":"safe"}').hexdigest()
        pending = asyncio.create_task(host.request_approval(
            approval_id="approval_1", task_id="task_1", tool_name="write_file",
            risk_class="R3", args_sha256=fingerprint, summary="Write src/app.py",
            timeout=10,
        ))
        await self._wait_for(lambda: bool(replica.approval_status()["incoming"]))
        incoming = replica.approval_status()["incoming"][0]
        self.assertEqual(incoming["args_sha256"], fingerprint)
        self.assertNotIn("arguments", incoming)
        self.assertNotIn("content", incoming)

        responded = await replica.respond_approval("approval_1", "APPROVE")
        self.assertTrue(responded["accepted"])
        result = await pending
        self.assertEqual(result["decision"], "APPROVE")
        self.assertEqual(result["responder_id"], self.replica.device_id)
        duplicate = await replica.respond_approval("approval_1", "APPROVE")
        self.assertTrue(duplicate["duplicate"])
        with self.assertRaises(TeamRuntimeError):
            await replica.respond_approval("approval_1", "DENY")

    async def test_approval_timeout_denies_without_a_peer_decision(self) -> None:
        host = await self._runtime(self.host, "host", approval_timeout=0.05)
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        result = await host.request_approval(
            approval_id="approval_timeout", task_id="task_1", tool_name="shell",
            risk_class="R4", args_sha256="a" * 64, summary="Run a command",
        )
        self.assertEqual(result["decision"], "DENY")
        self.assertEqual(result["status"], "timed_out")

    async def test_scope_claims_conflict_and_release_across_peers(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)

        claim = await replica.claim_scope(
            "task_1",
            paths=["src/parser.py"],
            symbols=["parse"],
            ttl_seconds=30,
            claim_id="claim_replica",
        )
        await self._wait_for(lambda: bool(host.activity.scope_locks(host_epoch=1)))
        await host.claim_scope(
            "task_1",
            paths=["src/parser.py"],
            symbols=["parse"],
            ttl_seconds=30,
            claim_id="claim_host",
        )
        await self._wait_for(
            lambda: len(replica.activity.scope_locks(host_epoch=1)) == 2
        )
        self.assertTrue(all(
            lock["conflicts"]
            for lock in replica.activity.scope_locks(host_epoch=1)
        ))

        renewed = await replica.renew_scope(
            "task_1", "claim_replica", ttl_seconds=60
        )
        self.assertEqual(renewed["event"]["data"]["ttl_seconds"], 60)
        await self._wait_for(lambda: any(
            lock["data"]["claim_id"] == "claim_replica"
            and lock["expires_at"] == renewed["event"]["created_at"] + 60
            for lock in host.activity.scope_locks(host_epoch=1)
        ))
        with self.assertRaises(TeamRuntimeError):
            await replica.renew_scope("task_1", "claim_missing")

        released = await replica.release_scope("task_1", "claim_replica")
        self.assertEqual(released["event"]["kind"], "SCOPE_RELEASE")
        await self._wait_for(
            lambda: [
                lock["author_device_record_id"]
                for lock in host.activity.scope_locks(host_epoch=1)
            ] == [self.host.device_id]
        )
        self.assertEqual(claim["event"]["data"]["claim_id"], "claim_replica")

    async def test_direct_peer_query_is_cached_and_shared_without_secrets(self) -> None:
        calls = []

        def answer(peer_id, task_id, question):
            calls.append((peer_id, task_id, question))
            return "Use the canonical parser. token=abcdefghijklmnop"

        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        other = await self._runtime(self.catchup, "catchup", query_provider=answer)
        await self._link(host, replica)
        await self._link(host, other)
        await self._link(replica, other)

        result = await replica.ask_peer(
            self.catchup.device_id,
            "Which parser is canonical? token=abcdefghijklmnop",
            "task_1",
        )

        self.assertTrue(result["accepted"])
        self.assertTrue(result["cached"])
        self.assertTrue(result["shared"])
        self.assertEqual(result["device_record_id"], self.catchup.device_id)
        self.assertIn("[REDACTED_SECRET]", result["answer"])
        self.assertEqual(calls, [(
            self.replica.device_id,
            "task_1",
            "Which parser is canonical? [REDACTED_SECRET]",
        )])
        await self._wait_for(lambda: bool(host.activity.blackboard()))
        self.assertTrue(any(
            event["kind"] == "PEER_QUERY_ANSWER"
            for event in host.activity.blackboard()
        ))
        for runtime in (host, replica, other):
            self.assertNotIn("abcdefghijklmnop", runtime.activity.path.read_text())

    async def test_coordinator_turn_is_committed_applied_archived_and_replicated(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        turn = self._verified_turn(host, "host-turn")

        result = await host.publish(turn)

        self.assertEqual(result["status"], "delivered")
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual((host.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual((replica.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual((replica.workspace_root / ".env").read_text(), "REPLICA-WORKSPACE_SECRET=local-only\n")
        self.assertEqual(host.mesh.last_applied_turn_seq, 1)
        self.assertEqual(replica.mesh.last_applied_turn_seq, 1)
        self.assertEqual(host.history.status()["records"], 1)
        self.assertEqual((replica.cognition.global_home / "USER.md").read_text(), "Cognition from host-turn\n")

    async def test_replica_submission_commits_once_and_completes_after_relay_ack(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        turn = self._verified_turn(replica, "replica-turn")

        result = await replica.publish(turn)

        self.assertEqual(result["status"], "delivered")
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual(self.control.commits[0].author_device_record_id, self.replica.device_id)
        self.assertEqual((host.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual((replica.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual(replica.outbox.pending_count, 0)
        self.assertEqual(host.history.status()["records"], 1)

    async def test_coordinator_turn_remains_queued_until_every_replica_acknowledges(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        failing_link = next(iter(host._links.values()))
        send_turn = failing_link.send_turn

        async def fail_send(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise TeamTransportError("Injected peer delivery failure.")

        failing_link.send_turn = fail_send
        turn = self._verified_turn(host, "coordinator-partial-fanout")
        failed = await host.publish(turn)
        self.assertEqual(failed["status"], "queued")
        self.assertEqual(host.outbox.pending_count, 1)
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual((host.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual((replica.workspace_root / "app.py").read_text(), "value = 1\n")

        failing_link.send_turn = send_turn
        delivered = await host.publish(turn)

        self.assertEqual(delivered["status"], "delivered")
        self.assertEqual(host.outbox.pending_count, 0)
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual((replica.workspace_root / "app.py").read_text(), "value = 2\n")

    async def test_peer_submission_retries_exactly_after_partial_fanout_failure(self) -> None:
        host = await self._runtime(self.host, "host")
        author = await self._runtime(self.replica, "replica")
        other = await self._runtime(self.catchup, "catchup")
        await self._link(host, author)
        await self._link(host, other)
        failing_link = next(
            link
            for link in host._links.values()
            if link.remote_device_id == other.local_device_id
        )
        send_turn = failing_link.send_turn

        async def fail_send(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise TeamTransportError("Injected peer delivery failure.")

        failing_link.send_turn = fail_send
        turn = self._verified_turn(author, "partial-fanout")
        failed = await asyncio.wait_for(author.publish(turn), timeout=2)
        self.assertEqual(failed["status"], "queued")
        self.assertEqual(author.outbox.pending_count, 1)
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual((author.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual((other.workspace_root / "app.py").read_text(), "value = 1\n")

        failing_link.send_turn = send_turn
        delivered = await author.publish(turn)

        self.assertEqual(delivered["status"], "delivered")
        self.assertEqual(author.outbox.pending_count, 0)
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual((other.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual(host.history.status()["records"], 1)

    async def test_synchronous_hook_stages_durably_for_async_flush(self) -> None:
        host = await self._runtime(self.host, "host")
        turn = self._verified_turn(host, "queued-turn")

        result = await asyncio.to_thread(host, turn)

        self.assertEqual(result["status"], "queued")
        self.assertEqual(host.outbox.pending_count, 1)
        flushed = await host.flush()
        self.assertEqual(flushed["delivered"], 1)
        self.assertEqual(host.outbox.pending_count, 0)
        self.assertEqual((host.workspace_root / "app.py").read_text(), "value = 2\n")

    async def test_restart_restores_progress_and_serves_verified_catchup(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        await host.publish(self._verified_turn(host, "initial-turn"))
        await replica.stop()
        await host.stop()
        host_data = self.root / "host-data"
        host_workspace = host.workspace_root
        host_ledger = host.ledger

        restarted_host = await self._runtime(
            self.host,
            "host-restarted",
            workspace=host_workspace,
            data_dir=host_data,
            ledger=host_ledger,
        )
        fresh_replica = await self._runtime(self.catchup, "catchup")
        await self._link(restarted_host, fresh_replica)
        await self._wait_for(lambda: fresh_replica.mesh.last_applied_turn_seq == 1)

        self.assertEqual(restarted_host.mesh.last_applied_turn_seq, 1)
        self.assertEqual((fresh_replica.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual(len(self.control.commits), 1)

    async def test_manual_handoff_verifies_the_new_lease_and_closes_old_links(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)

        status = await host.handoff(self.replica.device_id)

        self.assertTrue(status["running"])
        self.assertEqual(status["mode"], "TEAM_REPLICA_PEER")
        self.assertEqual(status["host_epoch"], 2)
        self.assertEqual(status["primary_device_record_id"], self.replica.device_id)
        self.assertEqual(status["peers"], [])
        with self.assertRaises(TeamRuntimeError):
            await host.handoff(self.observer.device_id)
        with self.assertRaises(TeamRuntimeError):
            await host.handoff(host.local_device_id)

    async def test_epoch_change_reconnects_roles_and_allows_new_coordinator_submission(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        self.control.failover(self.replica.device_id)

        await asyncio.gather(host.refresh(), replica.refresh())
        await self._wait_for(lambda: not host.status()["peers"] and not replica.status()["peers"])
        self.assertEqual(host.status()["mode"], "TEAM_REPLICA_PEER")
        self.assertEqual(replica.status()["mode"], "TEAM_PRIMARY_HOST")
        await self._link(host, replica)

        result = await host.publish(self._verified_turn(host, "post-failover"))

        self.assertEqual(result["status"], "delivered")
        self.assertEqual(len(self.control.commits), 1)
        self.assertEqual(self.control.commits[0].bundle.host_epoch, 2)
        self.assertEqual((replica.workspace_root / "app.py").read_text(), "value = 2\n")
        self.assertEqual((host.workspace_root / "app.py").read_text(), "value = 2\n")


    async def test_shared_task_queue_offers_claims_and_blocks_overlaps(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)

        await host.offer_task("task_parser", "Rewrite the parser", paths=["src/parser.py"])
        await replica.offer_task("task_ui", "Polish the renderer", paths=["src/ui.py"])
        await self._wait_for(lambda: len(host.offered_tasks()) == 2)
        self.assertEqual({item["data"]["task_id"] for item in replica.offered_tasks()},
                         {"task_parser", "task_ui"})

        claimed = await host.claim_next_task(paths=["src/ui.py"], symbols=["Renderer.draw"])

        self.assertEqual(claimed["task_id"], "task_parser")
        self.assertEqual(claimed["state"], "claimed")
        self.assertEqual(claimed["offered_by"], host.local_device_id)
        self.assertEqual(claimed["claimed_by"], host.local_device_id)
        await self._wait_for(lambda: len(replica.offered_tasks()) == 1)
        remaining = replica.offered_tasks()[0]
        self.assertEqual(remaining["data"]["task_id"], "task_ui")
        self.assertEqual(remaining["data"]["state"], "open")
        claimed_event = next(
            event for event in host.activity.recent_activity(limit=100, host_epoch=1)
            if event["kind"] == "TASK_OFFER" and event["data"]["task_id"] == "task_parser"
            and event["data"]["state"] == "claimed"
        )
        self.assertEqual(claimed_event["data"]["claim_id"], claimed["claim_id"])
        with self.assertRaises(TeamRuntimeError):
            await replica.claim_task("task_missing")

    async def test_claim_next_task_fails_when_every_offer_overlaps(self) -> None:
        host = await self._runtime(self.host, "host")
        await self._runtime(self.replica, "replica")
        await host.offer_task("task_only", "Only task", paths=["src/parser.py"])

        with self.assertRaises(TeamRuntimeError):
            await host.claim_next_task(paths=["src/parser.py/submodule.py"])

    async def test_offer_and_claim_validation_is_enforced_locally(self) -> None:
        host = await self._runtime(self.host, "host")
        with self.assertRaises(TeamRuntimeError):
            await host.offer_task("task_goal", "")
        with self.assertRaises(TeamRuntimeError):
            await host.offer_task("", "Missing id")
        with self.assertRaises(ValueError):
            host.offered_tasks(limit=0)

    async def test_conflict_report_is_dormant_without_jj_and_reports_with_adapter(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)

        dormant = await host.check_and_report_conflicts()
        if dormant["checked"]:
            self.fail("A real jj binary unexpectedly drove this test; use the fake path.")

        class _FakeAdapter:
            def __init__(self) -> None:
                self.calls = 0

            def is_available(self) -> bool:
                return True

            def conflict_change_ids(self) -> list[str]:
                self.calls += 1
                return ["abc123def", "zzz999fff"]

            def change_summary(self, change_id: str) -> str:
                return f"M app/{change_id}.py (conflict)"

            def conflicted_paths(self, summary: str) -> list[str]:
                return [
                    line.replace(" (conflict)", "").split()[-1]
                    for line in summary.splitlines()
                ]

        adapter = _FakeAdapter()
        host._jj_adapter = adapter
        result = await host.check_and_report_conflicts()

        self.assertEqual(adapter.calls, 1)
        self.assertTrue(result["checked"])
        self.assertEqual(result["conflicts"], 2)
        self.assertEqual(
            [item["change_id"] for item in result["reported"]],
            ["abc123def", "zzz999fff"],
        )
        await self._wait_for(lambda: len(replica.activity.recent_activity(
            limit=100, host_epoch=replica.mesh.current_epoch
        )) >= 2)
        conflict_events = [
            event for event in replica.activity.recent_activity(limit=100, host_epoch=replica.mesh.current_epoch)
            if event["kind"] == "CONFLICT_RECONCILE_NEEDED"
        ]
        self.assertEqual(
            sorted(event["data"]["change_id"] for event in conflict_events),
            ["abc123def", "zzz999fff"],
        )
        reported_paths = {
            event["data"]["change_id"]: event["paths"] for event in conflict_events
        }
        self.assertEqual(
            reported_paths,
            {"abc123def": ["app/abc123def.py"], "zzz999fff": ["app/zzz999fff.py"]},
        )

    async def test_peer_activity_advisor_reports_claims_states_and_contract_changes(self) -> None:
        host = await self._runtime(self.host, "host")
        replica = await self._runtime(self.replica, "replica")
        await self._link(host, replica)
        await replica.claim_scope(
            "task_parser", paths=["src/parser.py"], symbols=["Parser.parse"], ttl_seconds=300
        )
        await replica.peer_state("RUNNING")
        await self._wait_for(lambda: bool(host.activity.scope_locks(host_epoch=host.mesh.current_epoch)))

        advisor = host.peer_activity_advisor()
        self.assertIn("write_file", advisor.tools)
        target = "src/parser.py"
        block = advisor.advise("write_file", {"path": target})

        self.assertIsNotNone(block)
        self.assertEqual(block["relevance"], "direct-overlap")
        self.assertEqual(len(block["peers"]), 1)
        entry = block["peers"][0]
        self.assertEqual(entry["peer"], self.replica.device_id)
        self.assertEqual(entry["state"], "RUNNING")
        self.assertIn("src/parser.py", entry["claims"])
        self.assertIn("ask_peer", block["guidance"])
        self.assertIsNone(advisor.advise("write_file", {"path": "src/ui.py"}))
        self.assertIsNone(advisor.advise("shell", {"command": "ls"}))

        await replica.claim_scope(
            "task_parser", paths=["src/parser.py"], symbols=["Parser.parse"], ttl_seconds=300
        )
        await replica.release_scope(
            "task_parser", replica.activity.scope_locks(host_epoch=replica.mesh.current_epoch)[0]["data"]["claim_id"]
        )
        await self._wait_for(lambda: not host.activity.scope_locks(host_epoch=host.mesh.current_epoch))
        self.assertIsNone(advisor.advise("write_file", {"path": target}))

    async def test_peer_activity_advisor_uses_graphify_one_hop_and_contract_changes(self) -> None:
        class _Report:
            hop1_dependents = ["src/client.py"]

        class _Graphify:
            def compute_blast_radius(self, _root, paths):
                return _Report()

        class _FakeActivity:
            def scope_locks(self, *, host_epoch=None, now=None):
                return [{
                    "author_device_record_id": "dev_other",
                    "paths": ["src/client.py"],
                    "expires_at": 9999,
                    "data": {"task_id": "task_x", "claim_id": "claim_x"},
                }]

            def recent_activity(self, *, limit=50, host_epoch=None):
                return [{
                    "kind": "CONTRACT_CHANGE",
                    "author_device_record_id": "dev_other",
                    "created_at": int(time.time()),
                    "paths": ["src/models.py"],
                    "data": {"task_id": "task_x", "path": "src/models.py", "symbol": "Api.call", "before": "a", "after": "b"},
                }]

            def peer_activity(self, *, host_epoch=None):
                return [{"author_device_record_id": "dev_other", "data": {"state": "PLANNING"}}]

        workspace = self._workspace("advisor-ws")
        advisor = PeerActivityAdvisor(
            _FakeActivity(),
            local_device_id=self.host.device_id,
            host_epoch_provider=lambda: 1,
            workspace_root=workspace,
            graphify=_Graphify(),
        )
        block = advisor.advise("read_file", {"path": "src/models.py"})

        self.assertIsNotNone(block)
        self.assertEqual(block["relevance"], "1-hop-caller")
        self.assertEqual(block["peers"][0]["claims"], ["src/client.py"])
        rendered = render_peer_activity_block(block)
        self.assertIn('<peer_activity relevance="1-hop-caller">', rendered)
        self.assertIn("Peer dev_other — state PLANNING — claim: src/client.py", rendered)
        self.assertIn("planned contract change: Api.call (src/models.py)", rendered)
        self.assertTrue(rendered.rstrip().endswith("</peer_activity>"))

    async def test_peer_state_mapping_covers_ledger_transitions(self) -> None:
        self.assertEqual(peer_state_for_task_state("RUNNING"), "RUNNING")
        self.assertEqual(peer_state_for_task_state("waiting_approval"), "PLANNING")
        self.assertEqual(peer_state_for_task_state("SUCCEEDED"), "COMPLETED")
        self.assertEqual(peer_state_for_task_state("CANCELED"), "IDLE")
        self.assertIsNone(peer_state_for_task_state("UNKNOWN"))


if __name__ == "__main__":
    unittest.main()
