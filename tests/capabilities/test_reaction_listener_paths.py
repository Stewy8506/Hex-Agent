"""Tests for the mobile approval bridge (callbacks, reactions, authorization, timeout)."""

from __future__ import annotations

import threading
import unittest

from harness_core.capabilities.gateways.reaction_listener import ApprovalRequest, MobileApprovalBridge


def _request(request_id: str = "apr_1") -> ApprovalRequest:
    return ApprovalRequest(request_id=request_id, task_id="tsk_1", tool_name="run_command", arguments={"command": "ls"})


class TestApprovalBridge(unittest.TestCase):
    def test_starts_empty(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=0.05)
        self.assertFalse(bridge.has_pending("apr_1"))
        self.assertEqual(bridge.get_pending_requests(), [])

    def test_request_times_out(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=0.05)
        decision = bridge.request_approval(_request())
        self.assertEqual(decision.decision, "TIMEOUT")
        self.assertFalse(bridge.has_pending("apr_1"))

    def test_resolution_wakes_the_waiter(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=5)
        results: list = []

        def wait() -> None:
            results.append(bridge.request_approval(_request()))

        worker = threading.Thread(target=wait)
        worker.start()
        for _ in range(100):
            if bridge.has_pending("apr_1"):
                break
            threading.Event().wait(0.01)
        self.assertTrue(bridge.resolve_approval("apr_1", "y", "operator-1", platform="telegram", reason="ok"))
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0].decision, "APPROVE")
        self.assertEqual(results[0].responder_id, "operator-1")
        self.assertEqual(results[0].reason, "ok")

    def test_decision_normalization(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=5)
        for raw, expected in (("yes", "APPROVE"), ("reject", "DENY"), ("whatever", "DENY")):
            bridge._pending_requests["apr_x"] = {
                "request": _request("apr_x"),
                "event": threading.Event(),
                "decision": None,
            }
            self.assertTrue(bridge.resolve_approval("apr_x", raw, "u1"))
            self.assertEqual(bridge._pending_requests["apr_x"]["decision"].decision, expected)

    def test_authorization_whitelist(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=5, allowed_user_ids=["u1"])
        bridge._pending_requests["apr_x"] = {
            "request": _request("apr_x"),
            "event": threading.Event(),
            "decision": None,
        }
        self.assertFalse(bridge.resolve_approval("apr_x", "approve", "intruder"))
        self.assertTrue(bridge.has_pending("apr_x"))
        self.assertTrue(bridge.resolve_approval("apr_x", "approve", "u1"))

    def test_unknown_request(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=0.05)
        self.assertFalse(bridge.resolve_approval("nope", "approve", "u1"))

    def test_callback_parsing(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=5)
        bridge._pending_requests["apr_1"] = {
            "request": _request(),
            "event": threading.Event(),
            "decision": None,
        }
        self.assertTrue(bridge.handle_callback("telegram", "hex:approve:apr_1", "u1"))
        self.assertFalse(bridge.handle_callback("telegram", "hex:approve:missing", "u1"))

        bridge._pending_requests["apr_2"] = {
            "request": _request("apr_2"),
            "event": threading.Event(),
            "decision": None,
        }
        self.assertTrue(bridge.handle_callback("discord", "deny:apr_2", "u2"))
        self.assertEqual(bridge._pending_requests["apr_2"]["decision"].decision, "DENY")

        bridge._pending_requests["apr_3"] = {
            "request": _request("apr_3"),
            "event": threading.Event(),
            "decision": None,
        }
        self.assertFalse(bridge.handle_callback("discord", "explode:apr_3", "u2"))

    def test_reaction_emoji_mapping(self) -> None:
        bridge = MobileApprovalBridge(timeout_seconds=5)
        for index, (emoji, expected) in enumerate((("👍", "APPROVE"), ("❌", "DENY"))):
            request_id = f"apr_{expected}"
            bridge._pending_requests[request_id] = {
                "request": _request(request_id),
                "event": threading.Event(),
                "decision": None,
                "telegram_msg_id": 42 + index,
            }
            self.assertTrue(bridge.handle_reaction("telegram", 42 + index, "u1", emoji))
            self.assertEqual(bridge._pending_requests[request_id]["decision"].decision, expected)
        self.assertFalse(bridge.handle_reaction("telegram", 999, "u1", "👍"))
        bridge._pending_requests["apr_neutral"] = {
            "request": _request("apr_neutral"),
            "event": threading.Event(),
            "decision": None,
            "telegram_msg_id": 7,
        }
        self.assertFalse(bridge.handle_reaction("telegram", 7, "u1", "🎉"))
