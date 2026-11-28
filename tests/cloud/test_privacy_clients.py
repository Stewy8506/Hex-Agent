"""Opt-in telemetry, support, notification preference, and live notification tests."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from cloud.notifications import NotificationClient, NotificationError
from cloud.signaling import P2PSignalingClient
from cloud.support_client import SupportClient, SupportError
from cloud.telemetry import TelemetryClient, TelemetryError, validate_event


class PrivacyClientTests(unittest.TestCase):
    def test_telemetry_is_opt_in_and_allowlisted(self) -> None:
        disabled = TelemetryClient("https://backend.example")
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            self.assertEqual(
                disabled.record({"kind": "model_latency", "metrics": {"latency_ms": 12}}),
                {"accepted": False, "reason": "telemetry_disabled"},
            )
            urlopen.assert_not_called()

        enabled = TelemetryClient("https://backend.example", enabled=True)
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"accepted":true}'
            self.assertEqual(
                enabled.record({"kind": "model_latency", "metrics": {"latency_ms": 12, "provider": "openai"}}),
                {"accepted": True},
            )
            body = json.loads(urlopen.call_args.args[0].data)
            self.assertEqual(body["metrics"], {"latency_ms": 12, "provider": "openai"})

        for event in (
            {"kind": "model_latency", "metrics": {"prompt": "private"}},
            {"kind": "model_latency", "metrics": {"file_path": "/tmp/private"}},
            {"kind": "model_latency", "metrics": {"latency_ms": "12"}},
            {"kind": "model_latency", "metrics": {"provider": "private-provider"}},
            {"kind": "unknown", "metrics": {}},
            {"kind": "model_latency", "component": "/tmp/private", "metrics": {}},
        ):
            with self.subTest(event=event), self.assertRaises(TelemetryError):
                validate_event(event)

    def test_support_redacts_credentials_and_rejects_code_blocks(self) -> None:
        client = SupportClient("https://backend.example", access_token_provider=lambda: "token")
        secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"ticket_id":"tkt_1"}'
            client.create_ticket(
                "bug", f"Failure {secret}", f"api_key={secret}\nSeeing retries.",
                diagnostic_bundle_ref="r2://diag/redacted.zip",
            )
            request = urlopen.call_args.args[0]
            body = json.loads(request.data)
            self.assertNotIn(secret, request.data.decode())
            self.assertIn("<redacted-token>", body["subject"])
            self.assertIn("<redacted>", body["description"])
            self.assertEqual(request.get_header("Authorization"), "Bearer token")
            self.assertNotIn("token", request.full_url)

        with self.assertRaises(SupportError):
            client.create_ticket("bug", "Code", "```python\nprint('private')\n```")
        with self.assertRaises(SupportError):
            client.create_ticket("bug", "Bundle", "details", diagnostic_bundle_ref="https://example/bundle.zip")
        anonymous = SupportClient("https://backend.example", access_token_provider=lambda: None)
        with self.assertRaisesRegex(SupportError, "Not signed in"):
            anonymous.list_tickets()

    def test_notification_preferences_are_bounded_and_mandatory_categories_protected(self) -> None:
        client = NotificationClient("https://backend.example", access_token_provider=lambda: "token")
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"category":"update","enabled":false}'
            self.assertFalse(client.set_preference("update", False)["enabled"])
            request = urlopen.call_args.args[0]
            self.assertEqual(request.get_method(), "PUT")
            self.assertEqual(json.loads(request.data), {"enabled": False})
        for category in ("security", "billing"):
            with self.subTest(category=category), self.assertRaises(NotificationError):
                client.set_preference(category, False)
        with self.assertRaises(NotificationError):
            client.set_preference("unknown", True)

    def test_live_notifications_are_validated_deduplicated_and_bounded(self) -> None:
        signaling = P2PSignalingClient("dev_local")
        received: list[dict] = []
        signaling.on_notification(received.append)

        def notification(index: int) -> dict:
            return {
                "type": "notification",
                "notification": {
                    "notification_id": f"ntf_{index:014x}",
                    "category": "task",
                    "title": "Task updated",
                    "message": "A cloud task changed state.",
                    "created_at": 1_800_000_000,
                    "metadata": {"task_id": f"task_{index}"},
                },
            }

        signaling.handle_server_event(notification(1))
        signaling.handle_server_event(notification(1))
        self.assertEqual(len(received), 1)
        self.assertEqual(len(signaling.notifications()), 1)

        invalid = notification(2)
        invalid["notification"]["message"] = "Bearer secret-token-value"
        signaling.handle_server_event(invalid)
        invalid = notification(3)
        invalid["notification"]["category"] = "unknown"
        signaling.handle_server_event(invalid)
        self.assertEqual(len(signaling.notifications()), 1)

        for index in range(4, 200):
            signaling.handle_server_event(notification(index))
        self.assertEqual(len(signaling.notifications()), 128)
        self.assertEqual(len(signaling._notification_ids), 128)
        self.assertEqual(signaling.notifications()[0]["notification_id"], "ntf_00000000000048")


if __name__ == "__main__":
    unittest.main()
