"""Cloud task queue ACP surface: cloud/tasks/list, submit, and cancel.

The desktop surfaces the same queue the CLI manages. Responses stay bounded to
opaque encrypted refs and queue telemetry; payload bodies never cross this
boundary.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness_core.client.acp import ACPServer

TASK_ROW = {
    "task_id": "tsk_abc123",
    "user_id": "usr_private",
    "status": "QUEUED",
    "priority_label": "standard",
    "priority_weight": 2,
    "attempts": 1,
    "tokens_used": 1200,
    "created_at": 1_700_000_000,
    "updated_at": 1_700_000_060,
    "cancel_requested": 0,
    "encrypted_payload_ref": "r2://bucket/job.enc",
    "encrypted_result_ref": None,
    "error_code": None,
    "max_wall_seconds": 900,
    "max_tokens": 200_000,
    "allow_network": 0,
    "worker_id": "worker_private",
}


def _req(id_, method, params=None):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


class FakeAccount:
    base_url = "http://127.0.0.1:8787"

    def access_token(self) -> str:
        return "test-access-token"


class ACPCloudTaskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.server = ACPServer(
            workspace_root=self.tmp.name, config_dir=Path(self.tmp.name)
        )
        self.server._cloud_account = FakeAccount()
        self.client = Mock()
        self.client.list_tasks.return_value = [dict(TASK_ROW)]
        self.client.submit_task.return_value = {**TASK_ROW, "status": "QUEUED"}
        self.client.cancel_task.return_value = {
            **TASK_ROW,
            "status": "CANCELLED",
            "cancel_requested": 1,
            "encrypted_result_ref": None,
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _result(self, id_, method, params=None):
        response = self.server.handle_request(_req(id_, method, params))
        self.assertNotIn("error", response, response.get("error"))
        return response["result"]

    def test_list_projects_bounded_task_rows(self) -> None:
        with patch("cloud.cloud_tasks.CloudTaskClient", return_value=self.client) as factory:
            result = self._result(1, "cloud/tasks/list")
        factory.assert_called_once_with(
            "http://127.0.0.1:8787",
            access_token_provider=self.server.cloud_account.access_token,
        )
        [task] = result["tasks"]
        self.assertEqual(task["taskId"], "tsk_abc123")
        self.assertEqual(task["status"], "QUEUED")
        self.assertEqual(task["priority"], "standard")
        self.assertEqual(task["attempts"], 1)
        self.assertEqual(task["tokensUsed"], 1200)
        self.assertFalse(task["cancelRequested"])
        self.assertFalse(task["allowNetwork"])
        self.assertEqual(task["encryptedPayloadRef"], "r2://bucket/job.enc")
        self.assertNotIn("encryptedResultRef", task)
        self.assertNotIn("errorCode", task)
        # Account and worker identities never cross the ACP boundary.
        self.assertNotIn("user_private", str(task))
        self.assertNotIn("worker_private", str(task))

    def test_submit_forwards_bounds_and_returns_summary(self) -> None:
        with patch("cloud.cloud_tasks.CloudTaskClient", return_value=self.client):
            result = self._result(
                2,
                "cloud/tasks/submit",
                {
                    "encryptedPayloadRef": "r2://bucket/job.enc",
                    "priority": "interactive",
                    "maxWallSeconds": 120,
                    "maxTokens": 4096,
                    "maxRetries": 0,
                    "resultTtlSeconds": 3600,
                    "maxCpuSeconds": 60,
                    "maxMemoryMb": 512,
                    "maxDiskMb": 1024,
                    "allowNetwork": True,
                },
            )
        self.client.submit_task.assert_called_once_with(
            "r2://bucket/job.enc",
            priority="interactive",
            max_wall_seconds=120,
            max_tokens=4096,
            max_retries=0,
            result_ttl_seconds=3600,
            max_cpu_seconds=60,
            max_memory_mb=512,
            max_disk_mb=1024,
            allow_network=True,
        )
        self.assertEqual(result["task"]["taskId"], "tsk_abc123")

    def test_submit_defaults_match_cli(self) -> None:
        with patch("cloud.cloud_tasks.CloudTaskClient", return_value=self.client):
            self._result(
                3, "cloud/tasks/submit", {"encryptedPayloadRef": "s3://bucket/job.enc"}
            )
        self.client.submit_task.assert_called_once_with(
            "s3://bucket/job.enc",
            priority="standard",
            max_wall_seconds=900,
            max_tokens=200_000,
            max_retries=2,
            result_ttl_seconds=86_400,
            max_cpu_seconds=3600,
            max_memory_mb=4096,
            max_disk_mb=4096,
            allow_network=False,
        )

    def test_submit_rejects_invalid_parameters_before_network(self) -> None:
        for params in (
            {},
            {"encryptedPayloadRef": "   "},
            {"encryptedPayloadRef": "r2://b/j", "priority": "urgent"},
            {"encryptedPayloadRef": "r2://b/j", "maxWallSeconds": 0},
            {"encryptedPayloadRef": "r2://b/j", "maxTokens": 10_000_001},
            {"encryptedPayloadRef": "r2://b/j", "maxRetries": 11},
            {"encryptedPayloadRef": "r2://b/j", "maxMemoryMb": 32},
            {"encryptedPayloadRef": "r2://b/j", "allowNetwork": "yes"},
        ):
            response = self.server.handle_request(
                _req(4, "cloud/tasks/submit", params)
            )
            self.assertEqual(response["error"]["code"], -32602, params)
        self.client.submit_task.assert_not_called()

    def test_cancel_forwards_task_id_and_reports_result_ref(self) -> None:
        self.client.cancel_task.return_value = {
            **TASK_ROW,
            "status": "COMPLETED",
            "encrypted_result_ref": "r2://bucket/result.enc",
            "error_code": "TIMEOUT",
        }
        with patch("cloud.cloud_tasks.CloudTaskClient", return_value=self.client):
            result = self._result(5, "cloud/tasks/cancel", {"taskId": "tsk_abc123"})
        self.client.cancel_task.assert_called_once_with("tsk_abc123")
        self.assertEqual(result["task"]["status"], "COMPLETED")
        self.assertEqual(
            result["task"]["encryptedResultRef"], "r2://bucket/result.enc"
        )
        self.assertEqual(result["task"]["errorCode"], "TIMEOUT")

    def test_signed_out_errors_stay_generic(self) -> None:
        from cloud.cloud_tasks import CloudTaskError

        self.client.list_tasks.side_effect = CloudTaskError("Not signed in to HEX cloud.")
        with patch("cloud.cloud_tasks.CloudTaskClient", return_value=self.client):
            response = self.server.handle_request(_req(6, "cloud/tasks/list"))
        self.assertEqual(response["error"]["code"], -32000)
        self.assertEqual(response["error"]["message"], "Not signed in to HEX cloud.")

    def test_initialize_advertises_cloud_task_features(self) -> None:
        features = self.server.handle_request(_req(7, "initialize"))["result"][
            "capabilities"
        ]["features"]
        self.assertIn("cloud.tasks.read", features)
        self.assertIn("cloud.tasks.write", features)


if __name__ == "__main__":
    unittest.main()
