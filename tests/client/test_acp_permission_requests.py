"""Standard ACP permission requests mapped onto the approval bridge."""

from __future__ import annotations

import unittest
from typing import Any

from harness_core.capabilities.gateways.reaction_listener import ApprovalRequest
from harness_core.client.acp_approval import AcpApprovalBridge


def _request(**overrides: Any) -> ApprovalRequest:
    base: dict[str, Any] = {
        "request_id": "apr_1",
        "task_id": "tsk_a",
        "tool_name": "run_command",
        "arguments": {"command": "ls"},
        "risk_class": "R3",
        "blast_radius": "low",
    }
    base.update(overrides)
    return ApprovalRequest(**base)


class TestStandardPermissionRequests(unittest.TestCase):
    def _bridge(self, client_result: dict | None = None, *, standard: bool = True, error: Exception | None = None):
        self.emitted: list[dict] = []
        self.calls: list[tuple[str, dict, float]] = []

        def client_request(method: str, params: dict, timeout: float = 30.0) -> dict:
            self.calls.append((method, params, timeout))
            if error is not None:
                raise error
            return client_result or {}

        return AcpApprovalBridge(
            emit=self.emitted.append,
            session_for_task=lambda task_id: "acp_sess_1",
            workspace_root="/tmp",
            client_request=client_request,
            is_standard=lambda: standard,
        )

    def test_allow_once_maps_to_approve(self) -> None:
        bridge = self._bridge({"outcome": {"optionId": "allow_once"}})
        decision = bridge.request_approval(_request())
        self.assertEqual(decision.decision, "APPROVE")
        method, params, _ = self.calls[0]
        self.assertEqual(method, "session/request_permission")
        self.assertEqual(
            [option["optionId"] for option in params["options"]],
            ["allow_once", "allow_always", "reject_once"],
        )
        self.assertEqual(params["sessionId"], "acp_sess_1")
        self.assertEqual(params["toolCall"]["toolCallId"], "apr_1")
        self.assertEqual(self.emitted, [])  # no private notification in standard mode

    def test_allow_always_maps_to_scoped_approval(self) -> None:
        bridge = self._bridge({"outcome": {"optionId": "allow_always"}})
        self.assertEqual(bridge.request_approval(_request()).decision, "APPROVE")

    def test_reject_maps_to_deny(self) -> None:
        bridge = self._bridge({"outcome": {"optionId": "reject_once"}})
        self.assertEqual(bridge.request_approval(_request()).decision, "DENY")

    def test_cancelled_outcome_is_a_denial(self) -> None:
        bridge = self._bridge({"outcome": {"outcome": "cancelled"}})
        self.assertEqual(bridge.request_approval(_request()).decision, "DENY")

    def test_client_error_is_a_denial(self) -> None:
        bridge = self._bridge(error=RuntimeError("client gone"))
        self.assertEqual(bridge.request_approval(_request()).decision, "DENY")

    def test_non_standard_mode_uses_private_notification(self) -> None:
        bridge = self._bridge(standard=False)
        decision = bridge.request_approval(_request(timeout_seconds=0.05))
        self.assertEqual(decision.decision, "DENY")
        self.assertEqual(self.emitted[0]["method"], "session/approvalRequest")
        self.assertEqual(self.calls, [])
