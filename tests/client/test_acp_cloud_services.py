"""ACP cloud-service surfaces: telemetry, support, notification preferences,
and live notification push over the signaling link.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness_core.client.acp import ACPServer


class FakeAccount:
    base_url = "http://127.0.0.1:8787"

    def device_record_id(self) -> str:
        return "dev_local"

    def access_token(self) -> str:
        return "test-access-token"

    def peer_identity(self) -> object:
        return object()


class ACPCloudServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.server = ACPServer(workspace_root=self.tmp.name, config_dir=Path(self.tmp.name))
        self.server._cloud_account = FakeAccount()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _req(self, id_, method, params=None):
        return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}

    def test_telemetry_status_reflects_env_flag(self) -> None:
        with patch.dict("os.environ", {"HEX_TELEMETRY_ENABLED": ""}):
            self.assertFalse(self._req_result(1, "cloud/telemetry/status")["enabled"])
        with patch.dict("os.environ", {"HEX_TELEMETRY_ENABLED": "true"}):
            result = self._req_result(2, "cloud/telemetry/status")
        self.assertTrue(result["enabled"])
        self.assertEqual(result["base_url"], "http://127.0.0.1:8787")

    def test_telemetry_record_builds_event_and_uses_client(self) -> None:
        client = Mock()
        client.record.return_value = {"accepted": True}
        with patch("cloud.telemetry.TelemetryClient", return_value=client) as factory:
            result = self._req_result(3, "cloud/telemetry/record", {
                "kind": "model_latency",
                "metrics": {"latency_ms": 120},
                "component": "hex-cli",
                "version": "1.2.3",
                "os": "macos",
                "enabled": True,
            })
        self.assertEqual(result, {"accepted": True})
        factory.assert_called_once_with(
            "http://127.0.0.1:8787",
            enabled=True,
            access_token_provider=self.server.cloud_account.access_token,
        )
        event = client.record.call_args.args[0]
        self.assertEqual(
            event,
            {
                "kind": "model_latency",
                "metrics": {"latency_ms": 120},
                "component": "hex-cli",
                "version": "1.2.3",
                "os": "macos",
            },
        )

    def test_telemetry_record_defaults_and_opt_in_gate(self) -> None:
        client = Mock()
        client.record.return_value = {"accepted": False, "reason": "disabled"}
        with patch("cloud.telemetry.TelemetryClient", return_value=client) as factory:
            self._req_result(4, "cloud/telemetry/record", {"kind": "task_completed"})
        event = client.record.call_args.args[0]
        self.assertEqual(event, {"kind": "task_completed", "metrics": {}})
        self.assertFalse(factory.call_args.kwargs["enabled"])

    def test_telemetry_latency_forwards_kind(self) -> None:
        client = Mock()
        client.latency.return_value = {"p50_ms": 300.0, "sample_count": 5}
        with patch("cloud.telemetry.TelemetryClient", return_value=client):
            result = self._req_result(5, "cloud/telemetry/latency", {"kind": "sync_latency"})
        self.assertEqual(result, {"p50_ms": 300.0, "sample_count": 5})
        client.latency.assert_called_once_with("sync_latency")

    def test_support_create_passes_redaction_ready_fields(self) -> None:
        client = Mock()
        client.create_ticket.return_value = {"ticket_id": "sup_0001", "status": "open"}
        with patch("cloud.support_client.SupportClient", return_value=client) as factory:
            result = self._req_result(6, "cloud/support/create", {
                "category": "bug",
                "subject": "Sync stalls",
                "description": "Repro steps inside",
                "diagnostic_bundle_ref": "r2://diagnostics/abc",
                "incident_id": "inc_42",
            })
        self.assertEqual(result["ticket_id"], "sup_0001")
        factory.assert_called_once_with(
            "http://127.0.0.1:8787",
            access_token_provider=self.server.cloud_account.access_token,
        )
        client.create_ticket.assert_called_once_with(
            "bug",
            "Sync stalls",
            "Repro steps inside",
            diagnostic_bundle_ref="r2://diagnostics/abc",
            incident_id="inc_42",
        )

    def test_support_list_wraps_tickets(self) -> None:
        client = Mock()
        client.list_tickets.return_value = [{"ticket_id": "sup_0001"}]
        with patch("cloud.support_client.SupportClient", return_value=client):
            result = self._req_result(7, "cloud/support/list")
        self.assertEqual(result, {"tickets": [{"ticket_id": "sup_0001"}]})

    def test_notification_set_forwards_category_and_flag(self) -> None:
        client = Mock()
        client.set_preference.return_value = {"category": "alerts", "enabled": False}
        with patch("cloud.notifications.NotificationClient", return_value=client) as factory:
            result = self._req_result(8, "cloud/notifications/set", {
                "category": "alerts", "enabled": False,
            })
        self.assertEqual(result, {"category": "alerts", "enabled": False})
        factory.assert_called_once_with(
            "http://127.0.0.1:8787",
            access_token_provider=self.server.cloud_account.access_token,
        )
        client.set_preference.assert_called_once_with("alerts", False)

    def test_notification_push_emits_cloud_event(self) -> None:
        events: list[dict] = []
        self.server._emit = events.append
        notification = {
            "notification_id": "ntf_00000000000001",
            "category": "team_failover",
            "title": "Failover",
            "message": "Peer took over the task.",
            "created_at": 1700000000,
        }
        self.server._notification_push(notification)
        self.assertEqual(events[-1]["method"], "cloud/event")
        self.assertEqual(events[-1]["params"]["kind"], "notification")
        self.assertEqual(events[-1]["params"]["notification"], notification)

    def test_signal_start_registers_notification_push(self) -> None:
        link = Mock()
        link.status.return_value = {
            "running": True, "connected": False, "attempts": 0,
            "last_error": None, "base_url": "http://127.0.0.1:8787",
        }
        broker = Mock()
        broker.status.return_value = {
            "running": False, "local_device_id": "dev_local", "active_tunnels": [],
        }
        with patch("cloud.signaling.SignalLink", return_value=link), \
             patch.object(self.server, "_new_transport_broker", return_value=broker):
            self.server._signal_start()
        link.signaling.on_notification.assert_called_once_with(self.server._notification_push)
        link.start.assert_called_once()
        broker.start.assert_called_once()

    def _req_result(self, id_: int, method: str, params: dict | None = None) -> dict:
        return self.server.handle_request(self._req(id_, method, params))["result"]


if __name__ == "__main__":
    unittest.main()
