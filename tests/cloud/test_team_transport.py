"""End-to-end encrypted team-turn delivery, rejection, and failover catch-up."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from harness_core.capabilities.proof import sign_proof_artifact
from harness_core.core.models import TaskSubmitRequest
from harness_core.storage.cow import compute_tree_sha, export_delta_archive
from harness_core.storage.db import LedgerStore

from cloud.cognition_sync import CognitionSyncStore
from cloud.p2p_transport import InMemoryNetwork, PeerIdentity
from cloud.team_approval import (
    approval_request_digest,
    sign_approval_decision,
    sign_approval_request,
)
from cloud.team_fastlane import TeamActivityStore, make_activity_event
from cloud.team_mesh import (
    TeamMeshCoordinator,
    TurnCommitBundle,
    sign_turn_ack,
    sign_turn_commit,
    verify_turn_ack,
)
from cloud.team_replication import TeamReplicationService
from cloud.team_scope import TeamScopeAllocator
from cloud.team_transport import TeamPeerLink, TeamTransportError, TeamTurnPublisher
from cloud.updater import canonical_json_bytes, verify_signed_envelope


class _ServerKey:
    def __init__(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self._private = Ed25519PrivateKey.generate()
        self.public_key_hex = self._private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ).hex()

    def _envelope(self, payload: dict) -> dict:
        signature = base64.urlsafe_b64encode(
            self._private.sign(canonical_json_bytes(payload))
        ).rstrip(b"=").decode("ascii")
        return {"payload": payload, "signature": f"ed25519:{signature}", "etag": "test"}

    def lease(self, sequence: int = 0, primary: str = "dev_host_a", epoch: int = 1) -> dict:
        return self._envelope({
            "project_session_id": "proj_1",
            "host_epoch": epoch,
            "primary_device_record_id": primary,
            "last_committed_turn_seq": sequence,
        })

    def receipt(self, signed, primary: str = "dev_host_a") -> dict:
        bundle = signed.bundle
        return self._envelope({
            "project_session_id": bundle.project_session_id,
            "host_epoch": bundle.host_epoch,
            "primary_device_record_id": primary,
            "author_device_record_id": signed.author_device_record_id,
            "turn_seq": bundle.turn_seq,
            "bundle_digest": bundle.compute_digest(),
            "proof_merkle_root": bundle.proof_merkle_root,
        })


class TeamTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.author_ledger = LedgerStore(self.root / "author.db")
        self.replica_ledger = LedgerStore(self.root / "replica.db")
        self.base = self.root / "base"
        self.head = self.root / "head"
        self.replica_workspace = self.root / "replica-workspace"
        self.base.mkdir()
        self.head.mkdir()
        self.replica_workspace.mkdir()
        (self.base / "app.py").write_text("value = 1\n", encoding="utf-8")
        (self.head / "app.py").write_text("value = 2\n", encoding="utf-8")
        (self.replica_workspace / "app.py").write_text("value = 1\n", encoding="utf-8")
        (self.replica_workspace / ".env").write_text("LOCAL_ONLY=secret\n", encoding="utf-8")
        self.author = PeerIdentity.generate("dev_author")
        self.host = PeerIdentity.generate("dev_host_a")
        self.replica = PeerIdentity.generate("dev_replica")
        self.keys = {
            identity.device_id: identity.signing_public_key
            for identity in (self.author, self.host, self.replica)
        }
        self.author_cognition = CognitionSyncStore(
            self.head, global_home=self.root / "author-home", workspace_id="proj_1"
        )
        self.replica_cognition = CognitionSyncStore(
            self.replica_workspace,
            global_home=self.root / "replica-home",
            workspace_id="proj_1",
            ledger=self.replica_ledger,
        )
        (self.author_cognition.global_home / "USER.md").write_text(
            "Private replicated cognition\n", encoding="utf-8"
        )
        self.service = TeamReplicationService(
            self.root / "replica-data",
            self.replica_workspace,
            self.replica_ledger,
            self.replica_cognition,
        )
        self.server = _ServerKey()
        self.coordinator_mesh = TeamMeshCoordinator(
            self.host.device_id, self.server.public_key_hex, "proj_1"
        )
        self.coordinator_mesh.apply_signed_host_lease(self.server.lease())
        self.replica_mesh = TeamMeshCoordinator(
            self.replica.device_id,
            self.server.public_key_hex,
            "proj_1",
            replication_service=self.service,
        )
        self.replica_mesh.apply_signed_host_lease(self.server.lease())
        self.signed, self.payload = self._build_turn()

    def tearDown(self) -> None:
        self.author_ledger.close()
        self.replica_ledger.close()
        self.tmp.cleanup()

    def _build_turn(self, sequence: int = 1, *, signer=None):
        task = self.author_ledger.submit_task(TaskSubmitRequest(goal="transport verified team turn"))
        head_tree = compute_tree_sha(self.head)
        event = self.author_ledger.record_event(
            task["task_id"],
            "TURN_VERIFIED",
            reason_code="TEAM_TURN",
            attempt_id="att_1",
            workspace_tree_sha=head_tree,
            payload={"verified": True},
        )
        proof = self.author_ledger.save_proof_bundle(
            task_id=task["task_id"],
            attempt_id="att_1",
            git_diff_sha=hashlib.sha256(b"").hexdigest(),
            git_diff_text="",
            workspace_tree_sha=head_tree,
            runtime_digest="b" * 64,
            ast_impact={"modified_files": ["app.py"]},
            verification_results={"passed": True, "exit_code": 0},
        )
        signed_proof = sign_proof_artifact(
            proof, signer or self.author, project_session_id="proj_1", host_epoch=1, turn_seq=sequence
        )
        archive = self.root / f"turn-{sequence}.tar.gz"
        archive_sha = export_delta_archive(self.head, archive)
        bundle = TurnCommitBundle(
            project_session_id="proj_1",
            host_epoch=1,
            turn_seq=sequence,
            cow_delta_sha256="sha256:" + archive_sha,
            ledger_chain_tip="sha256:" + event["event_sha256"],
            memory_delta_sha256="sha256:" + self.author_cognition.export_manifest()["manifest_sha256"],
            proof_merkle_root=signed_proof.proof_merkle_root,
        )
        payload = {
            "version": 1,
            "workspace_archive_base64": base64.b64encode(archive.read_bytes()).decode("ascii"),
            "base_workspace_tree_sha": "sha256:" + compute_tree_sha(self.base),
            "signed_proof": signed_proof.to_dict(),
            "ledger_delta": self.author_ledger.export_sync_delta(task["task_id"], limit=5000),
            "cognition_manifest": self.author_cognition.export_manifest(),
        }
        return sign_turn_commit(bundle, signer or self.author), payload

    async def _links(
        self,
        *,
        commit=None,
        history=None,
        replica_mesh=None,
        frames=None,
        replica_server_public_key_hex=None,
        activity_sink=None,
        query_provider=None,
        approval_sink=None,
        approval_decision_sink=None,
        roles=None,
    ):
        def record(frame: bytes) -> bytes:
            if frames is not None:
                frames.append(frame)
            return frame

        network = InMemoryNetwork(frame_transform=record)
        host_endpoint = network.endpoint(self.host)
        replica_endpoint = network.endpoint(self.replica)
        host_session = await host_endpoint.connect(replica_endpoint)
        replica_session = await replica_endpoint.accept()
        mesh = replica_mesh or self.replica_mesh
        coordinator_link = TeamPeerLink(
            host_session,
            self.coordinator_mesh,
            self.host,
            self.keys.get,
            server_public_key_hex=self.server.public_key_hex,
            commit_turn=commit or (lambda _signed: self.server.receipt(_signed)),
            history_provider=history,
            activity_sink=activity_sink,
            query_provider=query_provider,
            approval_sink=approval_sink,
            approval_decision_sink=approval_decision_sink,
            device_role_provider=(roles or {}).get,
            timeout=5,
        )
        acks = []
        replica_link = TeamPeerLink(
            replica_session,
            mesh,
            self.replica,
            self.keys.get,
            server_public_key_hex=(
                replica_server_public_key_hex or self.server.public_key_hex
            ),
            ack_sink=lambda ack: acks.append(ack),
            activity_sink=activity_sink,
            query_provider=query_provider,
            approval_sink=approval_sink,
            approval_decision_sink=approval_decision_sink,
            device_role_provider=(roles or {}).get,
            timeout=5,
        )
        await asyncio.gather(coordinator_link.start(), replica_link.start())
        self.addAsyncCleanup(replica_link.close)
        self.addAsyncCleanup(coordinator_link.close)
        return coordinator_link, replica_link, acks

    async def _wait_for(self, predicate) -> None:
        for _ in range(500):
            if predicate():
                return
            await asyncio.sleep(0.01)
        self.fail("Timed out waiting for team transport state.")

    async def test_control_frames_cannot_interleave_turn_chunks(self) -> None:
        (self.head / "large.bin").write_bytes(os.urandom(700_000))
        self.signed, self.payload = self._build_turn()
        frames = []
        coordinator, _, _ = await self._links(frames=frames)
        sent = []
        session_send = coordinator.session.send

        async def record_send(frame: bytes) -> None:
            sent.append(frame)
            await session_send(frame)

        coordinator.session.send = record_send
        publish = asyncio.create_task(TeamTurnPublisher([coordinator])(self.signed, self.payload))
        controls = [
            asyncio.create_task(coordinator._send_control(
                "team_catchup_result",
                project_session_id="proj_1",
                first_seq=1,
                last_seq=1,
                available_seq=[],
            ))
            for _ in range(20)
        ]
        await asyncio.gather(publish, *controls)

        header_index = next(
            index for index, frame in enumerate(sent)
            if b'"type":"team_turn_begin"' in frame
        )
        self.assertTrue(sent[header_index + 1].startswith(b"HEX/TC1\0"))
        self.assertTrue(sent[header_index + 2].startswith(b"HEX/TC1\0"))

    async def test_signed_activity_is_acknowledged_and_relayed_idempotently(self) -> None:
        coordinator_store = TeamActivityStore(self.root / "coordinator", "proj_1")
        replica_store = TeamActivityStore(self.root / "replica", "proj_1")
        coordinator_events = []
        replica_events = []

        def activity_sink(envelope, sender_id, relayed):
            store = replica_store if relayed else coordinator_store
            (replica_events if relayed else coordinator_events).append((sender_id, relayed))
            return store.accept(
                envelope, self.keys[envelope["event"]["author_device_record_id"]]
            )

        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        coordinator, replica, _ = await self._links(
            roles=roles,
            activity_sink=activity_sink,
        )
        envelope = make_activity_event(
            signer=self.replica,
            project_session_id="proj_1",
            host_epoch=1,
            kind="BLACKBOARD_NOTE",
            summary="Shared invariant",
            data={"task_id": None, "body": "Keep parser behavior deterministic.", "pinned": True},
        )

        first = await replica.send_activity(envelope, wait=True)
        duplicate = await replica.send_activity(envelope, wait=True)
        self.assertTrue(first["accepted"])
        self.assertTrue(duplicate["accepted"])
        self.assertEqual(coordinator_events, [(self.replica.device_id, False)] * 2)
        self.assertEqual(len(coordinator_store.blackboard()), 1)

        await coordinator.send_activity(envelope)
        await self._wait_for(lambda: len(replica_store.blackboard()) == 1)
        self.assertEqual(replica_events, [(self.host.device_id, True)])
        self.assertEqual(replica_store.blackboard()[0]["data"]["body"], "Keep parser behavior deterministic.")

    async def test_peer_query_is_one_hop_bounded_and_redacted(self) -> None:
        calls = []

        async def answer(peer_id, task_id, question):
            calls.append((peer_id, task_id, question))
            return "Use the canonical parser. token=abcdefghijklmnop"

        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        coordinator, replica, _ = await self._links(
            roles=roles, query_provider=answer
        )
        result = await replica.ask_peer("Which parser is canonical?", "task_1")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["device_record_id"], self.host.device_id)
        self.assertIn("[REDACTED_SECRET]", result["answer"])
        self.assertEqual(calls, [(self.replica.device_id, "task_1", "Which parser is canonical?")])

    async def test_concurrent_activity_submissions_share_one_acknowledgement(self) -> None:
        calls = []

        async def accept(envelope, sender_id, relayed):
            calls.append(envelope["event"]["event_id"])
            await asyncio.sleep(0.02)
            return {"accepted": True}

        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        _, replica, _ = await self._links(roles=roles, activity_sink=accept)
        envelope = make_activity_event(
            signer=self.replica,
            project_session_id="proj_1",
            host_epoch=1,
            kind="PEER_STATE",
            summary="Working",
            data={"state": "RUNNING"},
        )

        results = await asyncio.gather(
            replica.send_activity(envelope, wait=True),
            replica.send_activity(envelope, wait=True),
        )

        self.assertTrue(all(result["accepted"] for result in results))
        self.assertEqual(calls, [envelope["event"]["event_id"]])

    async def test_activity_rejects_observers_and_stale_epochs(self) -> None:
        accepted = []

        def sink(envelope, sender_id, relayed):
            accepted.append(envelope["event"]["event_id"])
            return {"accepted": True}

        roles = {self.host.device_id: "developer", self.replica.device_id: "observer"}
        _, replica, _ = await self._links(roles=roles, activity_sink=sink)
        envelope = make_activity_event(
            signer=self.replica,
            project_session_id="proj_1",
            host_epoch=1,
            kind="PEER_STATE",
            summary="Working",
            data={"state": "RUNNING"},
        )

        with self.assertRaises(TeamTransportError):
            await replica.send_activity(envelope, wait=True)
        self.assertEqual(accepted, [])
        self.assertFalse(replica.closed)

        roles[self.replica.device_id] = "developer"
        stale = make_activity_event(
            signer=self.replica,
            project_session_id="proj_1",
            host_epoch=2,
            kind="PEER_STATE",
            summary="Working",
            data={"state": "RUNNING"},
        )
        with self.assertRaises(TeamTransportError):
            await replica.send_activity(stale, wait=True)
        self.assertEqual(accepted, [])

    async def test_forged_activity_closes_the_authenticated_peer_link(self) -> None:
        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        coordinator, replica, _ = await self._links(
            roles=roles, activity_sink=lambda *_args: {"accepted": True}
        )
        envelope = make_activity_event(
            signer=self.replica,
            project_session_id="proj_1",
            host_epoch=1,
            kind="PEER_STATE",
            summary="Working",
            data={"state": "RUNNING"},
        )
        envelope["event"]["summary"] = "Forged state"
        await replica.session.send(canonical_json_bytes({
            "protocol_version": 1,
            "type": "team_activity_submit",
            "envelope": envelope,
        }))

        await self._wait_for(lambda: coordinator.closed)
        self.assertTrue(coordinator.closed)

    async def test_peer_query_rejects_unavailable_and_ineligible_peers(self) -> None:
        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        _, replica, _ = await self._links(roles=roles)
        with self.assertRaises(TeamTransportError):
            await replica.ask_peer("Which parser is canonical?", "task_1")
        self.assertFalse(replica.closed)

        roles[self.host.device_id] = "observer"
        with self.assertRaises(TeamTransportError):
            await replica.ask_peer("Which parser is canonical?", "task_1")
        self.assertFalse(replica.closed)

    async def test_peer_query_replay_is_bounded_and_redacted(self) -> None:
        calls = []
        sent = []
        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        coordinator, _, _ = await self._links(
            roles=roles,
            query_provider=lambda peer, task, question: calls.append(
                (peer, task, question)
            ) or "Canonical parser",
        )
        session_send = coordinator.session.send

        async def record_send(frame: bytes) -> None:
            sent.append(json.loads(frame))
            await session_send(frame)

        coordinator.session.send = record_send
        fields = {
            "request_id": "a" * 32,
            "project_session_id": "proj_1",
            "task_id": "task_1",
            "question": "token=abcdefghijklmnop",
        }
        await coordinator._handle_query_request(fields)
        await coordinator._handle_query_request(fields)

        self.assertEqual(sent[-2]["type"], "team_query_result")
        self.assertEqual(sent[-1]["type"], "team_query_error")
        self.assertEqual(sent[-1]["error_code"], "REPLAYED")
        self.assertEqual(calls, [(
            self.replica.device_id, "task_1", "[REDACTED_SECRET]"
        )])

    async def test_slow_peer_query_responder_is_timed_out(self) -> None:
        async def answer(peer_id, task_id, question):
            await asyncio.sleep(1)
            return "Too late"

        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        coordinator, replica, _ = await self._links(
            roles=roles, query_provider=answer
        )
        coordinator.query_timeout = 0.05
        replica.query_timeout = 0.05
        started = asyncio.get_running_loop().time()

        with self.assertRaises(TeamTransportError):
            await replica.ask_peer("Which parser is canonical?", "task_1")

        self.assertLess(asyncio.get_running_loop().time() - started, 0.5)

    async def test_activity_queue_rejects_overflow(self) -> None:
        roles = {identity.device_id: "developer" for identity in (self.host, self.replica)}
        coordinator, replica, _ = await self._links(roles=roles)
        worker = replica._activity_send_task
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        for _ in range(256):
            replica._activity_outbound.put_nowait(None)
        envelope = make_activity_event(
            signer=self.replica,
            project_session_id="proj_1",
            host_epoch=1,
            kind="PEER_STATE",
            summary="Working",
            data={"state": "RUNNING"},
        )

        with self.assertRaises(TeamTransportError):
            await replica.send_activity(envelope)

    async def test_verified_turn_is_encrypted_chunked_applied_and_signed_acknowledged(self) -> None:
        (self.head / "large.bin").write_bytes(os.urandom(700_000))
        self.signed, self.payload = self._build_turn()
        frames = []
        commits = []

        async def commit(signed):
            commits.append(signed)
            return self.server.receipt(signed)

        coordinator, _, acks = await self._links(commit=commit, frames=frames)
        result = await TeamTurnPublisher([coordinator])(self.signed, self.payload)

        self.assertTrue(result["accepted"])
        self.assertEqual(len(commits), 1)
        self.assertEqual(self.coordinator_mesh.committed_turn_seq, 1)
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 1)
        self.assertEqual((self.replica_workspace / "app.py").read_text(), "value = 2\n")
        self.assertEqual((self.replica_workspace / ".env").read_text(), "LOCAL_ONLY=secret\n")
        self.assertEqual(
            (self.replica_cognition.global_home / "USER.md").read_text(),
            "Private replicated cognition\n",
        )
        self.assertGreater(coordinator.session.status()["bytes_sent"], 512 * 1024)
        self.assertEqual(len(acks), 1)
        self.assertEqual(
            verify_turn_ack(acks[0], self.replica.signing_public_key)["turn_seq"], 1
        )
        encrypted = b"".join(frames)
        self.assertNotIn(b"Private replicated cognition", encrypted)
        self.assertNotIn(self.payload["workspace_archive_base64"].encode(), encrypted)

    async def test_tampered_content_is_rejected_without_applying_or_acknowledging(self) -> None:
        coordinator, replica, acks = await self._links()
        tampered = copy.deepcopy(self.payload)
        tampered["base_workspace_tree_sha"] = "sha256:" + "0" * 64

        try:
            await coordinator.send_turn(
                self.signed, tampered, receipt=self.server.receipt(self.signed), commit=False
            )
        except TeamTransportError:
            pass
        except Exception as exc:
            self.fail(f"Tampered turn was not explicitly rejected: {exc}; {coordinator.status()}; {replica.status()}")

        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 0)
        self.assertEqual((self.replica_workspace / "app.py").read_text(), "value = 1\n")
        self.assertEqual(acks, [])

    async def test_non_active_coordinator_cannot_relay_content(self) -> None:
        mesh = TeamMeshCoordinator(
            self.replica.device_id,
            self.server.public_key_hex,
            "proj_1",
            replication_service=self.service,
        )
        mesh.apply_signed_host_lease(self.server.lease(primary="dev_other"))
        coordinator, replica, acks = await self._links(replica_mesh=mesh)

        try:
            await coordinator.send_turn(
                self.signed, self.payload, receipt=self.server.receipt(self.signed), commit=False
            )
        except TeamTransportError:
            pass
        except Exception as exc:
            self.fail(f"Untrusted relay was not explicitly rejected: {exc}; {coordinator.status()}; {replica.status()}")

        self.assertEqual(mesh.last_applied_turn_seq, 0)
        self.assertEqual(acks, [])

    async def test_invalid_server_receipt_prevents_all_peer_delivery(self) -> None:
        coordinator, _, _ = await self._links(commit=lambda _signed: {})
        publisher = TeamTurnPublisher([coordinator])

        with self.assertRaises(TeamTransportError):
            await publisher(self.signed, self.payload)

        self.assertEqual(self.coordinator_mesh.committed_turn_seq, 0)
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 0)

    async def test_replica_rejects_live_relay_with_untrusted_receipt_key(self) -> None:
        untrusted_server = _ServerKey()
        coordinator, replica, acks = await self._links(
            replica_server_public_key_hex=untrusted_server.public_key_hex
        )

        with self.assertRaises(TeamTransportError):
            await coordinator.send_turn(
                self.signed,
                self.payload,
                receipt=self.server.receipt(self.signed),
                commit=False,
            )

        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 0)
        self.assertEqual((self.replica_workspace / "app.py").read_text(), "value = 1\n")
        self.assertEqual(acks, [])
        self.assertIsNone(replica._incoming)

    async def test_failover_catchup_replays_contiguous_history_without_recommit(self) -> None:
        first_signed, first_payload = self.signed, self.payload
        (self.base / "app.py").write_text("value = 2\n", encoding="utf-8")
        (self.head / "app.py").write_text("value = 3\n", encoding="utf-8")
        second_signed, second_payload = self._build_turn(sequence=2)
        catchup_ledger = LedgerStore(self.root / "catchup.db")
        self.addCleanup(catchup_ledger.close)
        catchup_workspace = self.root / "catchup-workspace"
        catchup_workspace.mkdir()
        (catchup_workspace / "app.py").write_text("value = 1\n", encoding="utf-8")
        catchup_cognition = CognitionSyncStore(
            catchup_workspace,
            global_home=self.root / "catchup-home",
            workspace_id="proj_1",
            ledger=catchup_ledger,
        )
        service = TeamReplicationService(
            self.root / "catchup-data", catchup_workspace, catchup_ledger, catchup_cognition
        )
        mesh = TeamMeshCoordinator(
            self.replica.device_id,
            self.server.public_key_hex,
            "proj_1",
            replication_service=service,
        )
        mesh.apply_signed_host_lease(self.server.lease(sequence=2))
        self.coordinator_mesh.apply_signed_host_lease(self.server.lease(sequence=2))
        records = [
            {
                "signed": signed.to_dict(),
                "payload": payload,
                "receipt": self.server.receipt(signed),
            }
            for signed, payload in ((first_signed, first_payload), (second_signed, second_payload))
        ]
        commits = []
        coordinator, replica, acks = await self._links(
            commit=lambda signed: commits.append(signed),
            history=lambda _session, first, last: [
                record for record in records
                if first <= record["signed"]["bundle"]["turn_seq"] <= last
            ],
            replica_mesh=mesh,
        )

        try:
            await self._wait_for(lambda: mesh.last_applied_turn_seq == 2)
        except AssertionError:
            self.fail(f"Catch-up stalled: coordinator={coordinator.status()}; replica={replica.status()}; mesh={mesh.__dict__}")
        self.assertEqual((catchup_workspace / "app.py").read_text(), "value = 3\n")
        self.assertEqual([ack["turn_seq"] for ack in acks], [1, 2])
        self.assertEqual(commits, [])
        self.assertTrue(all(verify_turn_ack(ack, self.replica.signing_public_key) for ack in acks))
        self.assertIsNone(mesh.missing_turn_range)
        self.assertEqual(coordinator.mesh.committed_turn_seq, 2)

    async def test_catchup_rejects_unverified_backend_receipts(self) -> None:
        receipt = self.server.receipt(self.signed)
        receipt["signature"] = "ed25519:invalid"
        self.coordinator_mesh.apply_signed_host_lease(self.server.lease(sequence=1))
        self.replica_mesh.apply_signed_host_lease(self.server.lease(sequence=1))
        coordinator, _, _ = await self._links(
            history=lambda _session, _first, _last: [{
                "signed": self.signed.to_dict(),
                "payload": self.payload,
                "receipt": receipt,
            }],
        )

        await self._wait_for(lambda: coordinator.status()["last_error"] is not None)
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 0)
        self.assertEqual((self.replica_workspace / "app.py").read_text(), "value = 1\n")

    async def test_exact_signed_retry_reuses_receipt_and_replica_ack_is_idempotent(self) -> None:
        commits = []

        def commit(signed):
            commits.append(signed)
            return self.server.receipt(signed)

        coordinator, _, acks = await self._links(commit=commit)
        publisher = TeamTurnPublisher([coordinator])
        self.assertTrue((await publisher(self.signed, self.payload))["accepted"])
        self.assertTrue((await publisher(self.signed, self.payload))["accepted"])
        self.assertEqual(len(commits), 2)
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 1)
        self.assertEqual([ack["turn_seq"] for ack in acks], [1, 1])

    async def _peer_submission_links(self):
        coordinator_workspace = self.root / "coordinator-workspace"
        coordinator_workspace.mkdir()
        (coordinator_workspace / "app.py").write_text("value = 1\n", encoding="utf-8")
        (coordinator_workspace / ".env").write_text("COORDINATOR_ONLY=secret\n", encoding="utf-8")
        coordinator_ledger = LedgerStore(self.root / "coordinator.db")
        self.addCleanup(coordinator_ledger.close)
        coordinator_cognition = CognitionSyncStore(
            coordinator_workspace,
            global_home=self.root / "coordinator-home",
            workspace_id="proj_1",
            ledger=coordinator_ledger,
        )
        coordinator_service = TeamReplicationService(
            self.root / "coordinator-data",
            coordinator_workspace,
            coordinator_ledger,
            coordinator_cognition,
        )
        coordinator_mesh = TeamMeshCoordinator(
            self.host.device_id,
            self.server.public_key_hex,
            "proj_1",
            replication_service=coordinator_service,
        )
        coordinator_mesh.apply_signed_host_lease(self.server.lease())
        commits = []
        allocator = TeamScopeAllocator(
            self.root / "scope-data",
            local_device_id=self.host.device_id,
            server_public_key_hex=self.server.public_key_hex,
            lease_provider=lambda: self.server.lease(sequence=len(commits)),
        )
        history = []

        def commit(signed):
            commits.append(signed)
            return self.server.receipt(signed)

        def validate(signed, payload):
            task_id = payload["signed_proof"]["proof"]["task_id"]
            task_key = hashlib.sha256(
                (self.replica.device_id + "\0" + task_id).encode("utf-8")
            ).hexdigest()
            bundle = signed.bundle.to_dict()
            scope = {
                key: bundle[key]
                for key in ("project_session_id", "host_epoch", "turn_seq")
            }
            if not allocator.verify_reservation(task_key, scope):
                raise ValueError("Peer does not own the submitted turn scope.")
            coordinator_service.validate_turn(signed, payload, self.keys)

        def archive(signed, payload, receipt):
            history.append({
                "signed": signed.to_dict(),
                "payload": payload,
                "receipt": receipt,
            })

        network = InMemoryNetwork()
        host_endpoint = network.endpoint(self.host)
        author_endpoint = network.endpoint(self.replica)
        host_session = await host_endpoint.connect(author_endpoint)
        author_session = await author_endpoint.accept()
        coordinator = TeamPeerLink(
            host_session,
            coordinator_mesh,
            self.host,
            self.keys.get,
            server_public_key_hex=self.server.public_key_hex,
            commit_turn=commit,
            scope_allocator=allocator,
            device_role_provider=lambda _device_id: "developer",
            submission_validator=validate,
            history_sink=archive,
            timeout=5,
        )
        coordinator.submission_publisher = (
            lambda signed, payload, receipt: coordinator.send_turn(
                signed, payload, receipt=receipt, commit=False
            )
        )
        author = TeamPeerLink(
            author_session,
            self.replica_mesh,
            self.replica,
            self.keys.get,
            server_public_key_hex=self.server.public_key_hex,
            timeout=5,
        )
        await asyncio.gather(coordinator.start(), author.start())
        self.addAsyncCleanup(author.close)
        self.addAsyncCleanup(coordinator.close)
        signed, payload = self._build_turn(signer=self.replica)
        task_id = payload["signed_proof"]["proof"]["task_id"]
        return coordinator, author, allocator, commits, history, coordinator_mesh, signed, payload, task_id

    async def test_peer_authors_turn_after_remote_scope_reservation_and_receipt_backed_relay(self) -> None:
        coordinator, author, allocator, commits, history, coordinator_mesh, signed, payload, task_id = (
            await self._peer_submission_links()
        )

        scope = await author.reserve_scope(task_id)
        self.assertEqual(scope, {
            "project_session_id": "proj_1", "host_epoch": 1, "turn_seq": 1
        })
        result = await author.submit_turn(signed, payload)

        self.assertTrue(result["accepted"])
        self.assertEqual(result["ack"]["turn_seq"], 1)
        self.assertTrue(verify_turn_ack(result["ack"], self.host.signing_public_key))
        self.assertEqual(coordinator_mesh.last_applied_turn_seq, 1)
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 1)
        self.assertEqual((coordinator.mesh.replication_service.workspace_dir / "app.py").read_text(), "value = 2\n")
        self.assertEqual((self.replica_workspace / "app.py").read_text(), "value = 2\n")
        self.assertEqual((coordinator.mesh.replication_service.workspace_dir / ".env").read_text(), "COORDINATOR_ONLY=secret\n")
        self.assertEqual((self.replica_workspace / ".env").read_text(), "LOCAL_ONLY=secret\n")
        self.assertGreaterEqual(len(commits), 1)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["signed"], signed.to_dict())
        self.assertTrue(verify_signed_envelope(history[0]["receipt"], self.server.public_key_hex))
        self.assertEqual(allocator.status()["reserved_tasks"], 1)

    async def test_peer_submission_validates_payload_and_scope_before_backend_commit(self) -> None:
        coordinator, author, _allocator, commits, history, coordinator_mesh, signed, payload, task_id = (
            await self._peer_submission_links()
        )
        await author.reserve_scope(task_id)
        tampered = copy.deepcopy(payload)
        tampered["base_workspace_tree_sha"] = "sha256:" + "0" * 64

        with self.assertRaises(TeamTransportError):
            await asyncio.wait_for(author.submit_turn(signed, tampered), timeout=1)

        self.assertEqual(commits, [])
        self.assertEqual(history, [])
        self.assertEqual(coordinator_mesh.last_applied_turn_seq, 0)
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 0)
        self.assertEqual((coordinator.mesh.replication_service.workspace_dir / "app.py").read_text(), "value = 1\n")

    async def test_observer_peer_cannot_reserve_a_turn_scope(self) -> None:
        coordinator, author, allocator, commits, _history, _mesh, _signed, payload, task_id = (
            await self._peer_submission_links()
        )
        coordinator.device_role_provider = lambda _device_id: "observer"

        with self.assertRaises(TeamTransportError):
            await asyncio.wait_for(author.reserve_scope(task_id), timeout=1)

        self.assertEqual(allocator.status()["reserved_tasks"], 0)
        self.assertEqual(commits, [])

    async def test_non_contiguous_sequence_is_rejected_before_backend_submission(self) -> None:
        self.coordinator_mesh.apply_signed_host_lease(self.server.lease(sequence=1))
        commits = []
        coordinator, _, _ = await self._links(commit=lambda signed: commits.append(signed))
        skipped = sign_turn_commit(
            TurnCommitBundle(
                project_session_id="proj_1",
                host_epoch=1,
                turn_seq=3,
                cow_delta_sha256=self.signed.bundle.cow_delta_sha256,
                ledger_chain_tip=self.signed.bundle.ledger_chain_tip,
                memory_delta_sha256=self.signed.bundle.memory_delta_sha256,
                proof_merkle_root=self.signed.bundle.proof_merkle_root,
            ),
            self.author,
        )
        with self.assertRaises(TeamTransportError):
            await coordinator.commit_signed(skipped)
        self.assertEqual(commits, [])

    async def test_pending_historical_turn_verifies_receipt_after_failover(self) -> None:
        self.coordinator_mesh.apply_signed_host_lease(self.server.lease(sequence=1, epoch=2))
        self.replica_mesh.apply_signed_host_lease(self.server.lease(sequence=1, epoch=2))
        commits = []
        coordinator, _, acks = await self._links(
            commit=lambda signed: commits.append(signed) or self.server.receipt(signed)
        )

        result = await TeamTurnPublisher([coordinator])(self.signed, self.payload)

        self.assertTrue(result["accepted"])
        self.assertEqual(commits, [self.signed])
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 1)
        self.assertEqual([ack["host_epoch"] for ack in acks], [1])

    async def test_conflicting_historical_sequence_is_not_relayed(self) -> None:
        self.coordinator_mesh.apply_signed_host_lease(self.server.lease(sequence=1, epoch=2))
        self.replica_mesh.apply_signed_host_lease(self.server.lease(sequence=1, epoch=2))
        commits = []
        coordinator, _, acks = await self._links(
            commit=lambda signed: commits.append(signed) or self.server.receipt(self.signed)
        )
        conflicting = sign_turn_commit(
            TurnCommitBundle(
                project_session_id="proj_1",
                host_epoch=1,
                turn_seq=1,
                cow_delta_sha256="sha256:" + "a" * 64,
                ledger_chain_tip=self.signed.bundle.ledger_chain_tip,
                memory_delta_sha256=self.signed.bundle.memory_delta_sha256,
                proof_merkle_root=self.signed.bundle.proof_merkle_root,
            ),
            self.author,
        )

        with self.assertRaises(TeamTransportError):
            await coordinator.commit_signed(conflicting)
        self.assertEqual(commits, [conflicting])
        self.assertEqual(acks, [])
        self.assertEqual(self.replica_mesh.last_applied_turn_seq, 0)

    def _approval_envelope(self, *, epoch: int = 1, request_id: str = "approval_1"):
        now = int(time.time())
        return sign_approval_request(
            {
                "version": 1,
                "request_id": request_id,
                "project_session_id": "proj_1",
                "host_epoch": epoch,
                "task_id": "task_1",
                "tool_name": "write_file",
                "risk_class": "R3",
                "args_sha256": "a" * 64,
                "summary": "Write src/app.py",
                "created_at": now,
                "expires_at": now + 60,
                "nonce": "1" * 32,
                "author_device_record_id": self.replica.device_id,
            },
            self.replica,
            "proj_1",
        )

    async def test_approval_request_and_decision_require_authenticated_acknowledgements(self) -> None:
        incoming = []
        decisions = []
        coordinator, author, _ = await self._links(
            roles={
                self.host.device_id: "developer",
                self.replica.device_id: "developer",
            },
            approval_sink=lambda envelope, sender: incoming.append((envelope, sender)) or {"accepted": True},
            approval_decision_sink=lambda envelope, sender: decisions.append((envelope, sender)) or {"accepted": True},
        )
        envelope = self._approval_envelope()
        accepted = await author.request_approval(envelope)
        self.assertTrue(accepted["accepted"])
        self.assertEqual(incoming[0][1], self.replica.device_id)
        self.assertNotIn("arguments", incoming[0][0]["value"])

        request = incoming[0][0]["value"]
        decision = sign_approval_decision(
            {
                "version": 1,
                "request_id": request["request_id"],
                "request_digest": approval_request_digest(request),
                "decision": "APPROVE",
                "responder_device_record_id": self.host.device_id,
                "created_at": int(time.time()),
                "nonce": "2" * 32,
            },
            self.host,
        )
        delivered = await coordinator.send_approval_decision(decision)
        self.assertTrue(delivered["accepted"])
        self.assertEqual(decisions[0][1], self.host.device_id)
        with self.assertRaises(TeamTransportError):
            await coordinator.send_approval_decision(decision)
        self.assertEqual(len(decisions), 1)

    async def test_observer_identity_stale_epoch_and_malformed_approval_requests_are_rejected(self) -> None:
        received = []
        coordinator, author, _ = await self._links(
            roles={
                self.host.device_id: "developer",
                self.replica.device_id: "observer",
            },
            approval_sink=lambda envelope, sender: received.append(envelope) or {"accepted": True},
        )
        cases = [
            self._approval_envelope(request_id="approval_observer"),
            self._approval_envelope(epoch=2, request_id="approval_stale"),
        ]
        tampered = self._approval_envelope(request_id="approval_tampered")
        tampered["value"]["author_device_record_id"] = self.host.device_id
        cases.append(tampered)
        extra = self._approval_envelope(request_id="approval_extra")
        extra["value"]["arguments"] = {"secret": "not-allowed"}
        cases.append(extra)
        for envelope in cases:
            await author._send_control("team_approval_request", envelope=envelope)
        await self._wait_for(lambda: coordinator.status()["last_error"] is not None)
        self.assertEqual(received, [])

    async def test_unsolicited_and_conflicting_approval_decisions_are_rejected(self) -> None:
        received = []
        coordinator, author, _ = await self._links(
            roles={
                self.host.device_id: "developer",
                self.replica.device_id: "developer",
            },
            approval_sink=lambda envelope, sender: {"accepted": True},
            approval_decision_sink=lambda envelope, sender: received.append(envelope) or {"accepted": True},
        )
        now = int(time.time())
        unsolicited = sign_approval_decision(
            {
                "version": 1,
                "request_id": "approval_missing",
                "request_digest": "a" * 64,
                "decision": "APPROVE",
                "responder_device_record_id": self.host.device_id,
                "created_at": now,
                "nonce": "2" * 32,
            },
            self.host,
        )
        await coordinator._send_control("team_approval_decision", envelope=unsolicited)
        await self._wait_for(lambda: author.status()["last_error"] is not None)
        self.assertEqual(received, [])

        envelope = self._approval_envelope(request_id="approval_valid")
        await author.request_approval(envelope)
        request = envelope["value"]
        base = {
            "version": 1,
            "request_id": request["request_id"],
            "request_digest": approval_request_digest(request),
            "decision": "APPROVE",
            "responder_device_record_id": self.host.device_id,
            "created_at": now,
            "nonce": "3" * 32,
        }
        conflict = sign_approval_decision({**base, "request_digest": "b" * 64}, self.host)
        with self.assertRaises(TeamTransportError):
            await coordinator.send_approval_decision(conflict)
        self.assertEqual(received, [])

    async def test_signed_ack_rejects_changed_binding(self) -> None:
        ack = sign_turn_ack(self.replica, "proj_1", 1, 1, "a" * 64)
        ack["turn_seq"] = 2
        with self.assertRaises(ValueError):
            verify_turn_ack(ack, self.replica.signing_public_key)
