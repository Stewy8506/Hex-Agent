"""Cryptographic and privacy invariants for signed Team approvals."""

from __future__ import annotations

import copy
import time
import unittest

from cloud.p2p_transport import PeerIdentity
from cloud.team_approval import (
    TeamApprovalError,
    approval_request_digest,
    sign_approval_decision,
    sign_approval_request,
    validate_approval_decision,
    validate_approval_request,
    verify_approval_decision,
    verify_approval_request,
)


class TeamApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.author = PeerIdentity.generate("dev_author")
        self.responder = PeerIdentity.generate("dev_responder")
        self.other = PeerIdentity.generate("dev_other")
        self.now = int(time.time())

    def request(self, **overrides):
        value = {
            "version": 1,
            "request_id": "approval_1",
            "project_session_id": "proj_1",
            "host_epoch": 3,
            "task_id": "task_1",
            "tool_name": "write_file",
            "risk_class": "R3",
            "args_sha256": "a" * 64,
            "summary": "Write src/app.py",
            "created_at": self.now,
            "expires_at": self.now + 60,
            "nonce": "1" * 32,
            "author_device_record_id": self.author.device_id,
        }
        value.update(overrides)
        return value

    def envelope(self, **overrides):
        return sign_approval_request(
            self.request(**overrides), self.author, "proj_1"
        )

    def decision(self, request, **overrides):
        value = {
            "version": 1,
            "request_id": request["request_id"],
            "request_digest": approval_request_digest(request),
            "decision": "APPROVE",
            "responder_device_record_id": self.responder.device_id,
            "created_at": self.now,
            "nonce": "2" * 32,
        }
        value.update(overrides)
        return sign_approval_decision(value, self.responder)

    def test_request_and_decision_are_exact_domain_separated_signatures(self) -> None:
        envelope = self.envelope()
        request = verify_approval_request(
            envelope,
            project_session_id="proj_1",
            public_key=self.author.signing_public_key,
            now=self.now,
        )
        signed_decision = self.decision(request)
        decision = verify_approval_decision(
            signed_decision,
            public_key=self.responder.signing_public_key,
            now=self.now,
        )
        self.assertEqual(decision["request_digest"], approval_request_digest(request))
        self.assertEqual(decision["decision"], "APPROVE")
        with self.assertRaises(TeamApprovalError):
            verify_approval_decision(
                envelope,
                public_key=self.author.signing_public_key,
                now=self.now,
            )
        with self.assertRaises(TeamApprovalError):
            verify_approval_request(
                signed_decision,
                project_session_id="proj_1",
                public_key=self.responder.signing_public_key,
                now=self.now,
            )

    def test_wrong_key_tampering_and_extra_fields_fail_closed(self) -> None:
        envelope = self.envelope()
        with self.assertRaises(TeamApprovalError):
            verify_approval_request(
                envelope,
                project_session_id="proj_1",
                public_key=self.other.signing_public_key,
                now=self.now,
            )
        tampered = copy.deepcopy(envelope)
        tampered["value"]["args_sha256"] = "b" * 64
        with self.assertRaises(TeamApprovalError):
            verify_approval_request(
                tampered,
                project_session_id="proj_1",
                public_key=self.author.signing_public_key,
                now=self.now,
            )
        extra = copy.deepcopy(envelope)
        extra["value"]["arguments"] = {"secret": "must-not-travel"}
        with self.assertRaises(TeamApprovalError):
            verify_approval_request(
                extra,
                project_session_id="proj_1",
                public_key=self.author.signing_public_key,
                now=self.now,
            )

    def test_expiry_acceptance_window_and_session_are_enforced(self) -> None:
        for now in (self.now - 301, self.now + 61):
            with self.subTest(now=now), self.assertRaises(TeamApprovalError):
                verify_approval_request(
                    self.envelope(),
                    project_session_id="proj_1",
                    public_key=self.author.signing_public_key,
                    now=now,
                )
        with self.assertRaises(TeamApprovalError):
            verify_approval_request(
                self.envelope(),
                project_session_id="proj_other",
                public_key=self.author.signing_public_key,
                now=self.now,
            )
        request = verify_approval_request(
            self.envelope(),
            project_session_id="proj_1",
            public_key=self.author.signing_public_key,
            now=self.now,
        )
        decision = self.decision(request)
        for now in (self.now - 301, self.now + 301):
            with self.subTest(decision_now=now), self.assertRaises(TeamApprovalError):
                verify_approval_decision(
                    decision,
                    public_key=self.responder.signing_public_key,
                    now=now,
                )

    def test_malformed_types_nonces_digests_and_risk_fail_validation(self) -> None:
        invalid = (
            {"version": True},
            {"host_epoch": 0},
            {"risk_class": "R0"},
            {"args_sha256": "not-a-digest"},
            {"nonce": "short"},
            {"created_at": True},
            {"expires_at": self.now + 301},
            {"request_id": "bad:id"},
            {"task_id": ""},
        )
        for override in invalid:
            with self.subTest(override=override), self.assertRaises(TeamApprovalError):
                validate_approval_request(self.request(**override), "proj_1")
        request = self.request()
        digest = approval_request_digest(request)
        for override in (
            {"request_digest": "bad"},
            {"decision": "allow"},
            {"responder_device_record_id": "bad:id"},
            {"nonce": "z" * 32},
            {"created_at": 0},
        ):
            value = {
                "version": 1,
                "request_id": request["request_id"],
                "request_digest": digest,
                "decision": "APPROVE",
                "responder_device_record_id": self.responder.device_id,
                "created_at": self.now,
                "nonce": "2" * 32,
                **override,
            }
            with self.subTest(decision=override), self.assertRaises(TeamApprovalError):
                validate_approval_decision(value)

    def test_summary_redaction_precedes_signing_and_raw_arguments_are_rejected(self) -> None:
        envelope = self.envelope(summary="token sk-secret1234567890 password=hunter2")
        request = verify_approval_request(
            envelope,
            project_session_id="proj_1",
            public_key=self.author.signing_public_key,
            now=self.now,
        )
        self.assertNotIn("sk-secret1234567890", request["summary"])
        self.assertNotIn("hunter2", request["summary"])
        self.assertNotIn("arguments", request)
        self.assertNotIn("content", request)

    def test_decision_is_bound_to_the_exact_request_digest(self) -> None:
        request = self.request()
        envelope = self.decision(request)
        changed = {**request, "args_sha256": "b" * 64}
        self.assertNotEqual(approval_request_digest(request), approval_request_digest(changed))
        tampered = copy.deepcopy(envelope)
        tampered["value"]["request_digest"] = approval_request_digest(changed)
        with self.assertRaises(TeamApprovalError):
            verify_approval_decision(
                tampered,
                public_key=self.responder.signing_public_key,
                now=self.now,
            )


if __name__ == "__main__":
    unittest.main()
