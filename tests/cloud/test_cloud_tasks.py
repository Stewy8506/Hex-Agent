"""Cloud task and worker client contracts, including credential non-disclosure."""

from __future__ import annotations

import io
import json
import os
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

from cloud.cloud_tasks import (
    CloudTaskClient,
    CloudTaskError,
    load_worker_api_key,
    store_worker_api_key,
)
from cloud.session import MemorySecretStore

WORKER_SECRET = "worker-key-that-must-never-be-printed-123456"


class CloudTaskClientTests(unittest.TestCase):
    def test_user_and_worker_authentication_are_scoped_and_never_in_urls(self) -> None:
        user = CloudTaskClient("https://backend.example", access_token_provider=lambda: "user-token")
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
                "task_id": "task_1", "status": "QUEUED"
            }).encode()
            user.submit_task("r2://bucket/opaque.enc")
            request = urlopen.call_args.args[0]
            self.assertEqual(request.get_header("Authorization"), "Bearer user-token")
            self.assertNotIn("user-token", request.full_url)
            self.assertNotIn("X-api-key", request.headers)

        worker = CloudTaskClient("https://backend.example", worker_api_key=WORKER_SECRET)
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
                "task": {"task_id": "task_2", "status": "PLANNING"}
            }).encode()
            self.assertEqual(worker.claim_task()["task_id"], "task_2")
            request = urlopen.call_args.args[0]
            self.assertEqual(request.get_header("X-api-key"), WORKER_SECRET)
            self.assertIsNone(request.get_header("Authorization"))
            self.assertNotIn(WORKER_SECRET, request.full_url)
            self.assertEqual(json.loads(request.data), {"lease_seconds": 30})

    def test_errors_and_malformed_payloads_do_not_echo_secrets(self) -> None:
        client = CloudTaskClient("https://backend.example", worker_api_key=WORKER_SECRET)
        error = urllib.error.HTTPError(
            "https://backend.example", 401, "Unauthorized", {},
            io.BytesIO(WORKER_SECRET.encode()),
        )
        with patch("cloud.auth_client.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(CloudTaskError) as caught:
                client.get_worker_task("task_1")
        self.assertNotIn(WORKER_SECRET, str(caught.exception))
        self.assertIn("401", str(caught.exception))
        with self.assertRaises(ValueError):
            client.complete_task("task_1", "https://secret.example/" + WORKER_SECRET)
        with self.assertRaises(ValueError):
            client.get_worker_task("../" + WORKER_SECRET)
        with self.assertRaises(ValueError):
            CloudTaskClient("https://user:password@backend.example", worker_api_key=WORKER_SECRET)

    def test_no_content_claim_is_none_and_exact_retries_are_preserved(self) -> None:
        client = CloudTaskClient("https://backend.example", worker_api_key=WORKER_SECRET)
        with patch("cloud.auth_client.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b""
            self.assertIsNone(client.claim_task())
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
                "status": "COMPLETED", "tokens_used": 12
            }).encode()
            first = client.complete_task("task_1", "s3://bucket/result.enc", tokens_used=12)
            second = client.complete_task("task_1", "s3://bucket/result.enc", tokens_used=12)
            self.assertEqual(first, second)
            self.assertEqual(
                json.loads(urlopen.call_args.args[0].data),
                {"encrypted_result_ref": "s3://bucket/result.enc", "tokens_used": 12},
            )

    def test_event_stream_emits_only_minimal_state(self) -> None:
        client = CloudTaskClient("https://backend.example", access_token_provider=lambda: "user-token")
        response = MagicMock()
        response.__enter__.return_value = response
        response.readline.side_effect = [
            b"event: task.state\n",
            b'data: {"task_id":"task_1","status":"RUNNING","priority":"standard",'
            b'"attempt":2,"tokens_used":5,"updated_at":10,"encrypted_payload_ref":"secret"}\n',
            b"\n", b"",
        ]
        with patch("cloud.auth_client.urllib.request.urlopen", return_value=response):
            events = list(client.iter_task_events(max_seconds=5))
        self.assertEqual(events, [{
            "task_id": "task_1", "status": "RUNNING", "priority": "standard",
            "attempt": 2, "tokens_used": 5, "updated_at": 10,
        }])
        self.assertNotIn("encrypted_payload_ref", events[0])

    def test_worker_key_uses_dedicated_keychain_account(self) -> None:
        store = MemorySecretStore()
        store_worker_api_key(WORKER_SECRET, store=store)
        self.assertEqual(load_worker_api_key(store=store), WORKER_SECRET)
        with self.assertRaises(ValueError):
            store_worker_api_key("short", store=store)


class CloudTaskCliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("harness_core.config_loader.load_hex_environment"), \
             patch.dict(os.environ, {"HEX_CLOUD_WORKER_API_KEY": WORKER_SECRET}), \
             redirect_stdout(stdout), redirect_stderr(stderr):
            from harness_core.client.cli import main

            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_worker_dispatch_uses_server_identity_and_redacts_output(self) -> None:
        with patch("harness_core.client.commands.cloud_tasks.CloudTaskClient") as client_type:
            client_type.return_value.claim_task.return_value = {
                "task_id": "task_1", "status": "PLANNING", "worker_id": "key_id_1"
            }
            code, stdout, stderr = self._run([
                "cloud", "--base-url", "https://backend.example", "--json",
                "worker", "claim", "--lease-seconds", "15",
            ])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["task"]["worker_id"], "key_id_1")
        self.assertNotIn(WORKER_SECRET, stdout + stderr)
        client_type.return_value.claim_task.assert_called_once_with(lease_seconds=15)

    def test_create_key_saves_once_and_never_prints_key_material(self) -> None:
        with patch("harness_core.client.commands.cloud_tasks.CloudTaskClient") as client_type, \
             patch("harness_core.client.commands.cloud_tasks.store_worker_api_key") as save:
            client_type.return_value.create_worker_key.return_value = {
                "key_id": "key_1", "api_key": WORKER_SECRET, "scopes": "tasks:claim"
            }
            code, stdout, stderr = self._run([
                "cloud", "--base-url", "https://backend.example", "--json",
                "worker", "create-key", "--name", "runner",
            ])
        self.assertEqual((code, stderr), (0, ""))
        self.assertNotIn(WORKER_SECRET, stdout + stderr)
        self.assertNotIn("api_key", json.loads(stdout))
        self.assertEqual(json.loads(stdout)["worker_key"], "saved in OS keychain")
        save.assert_called_once_with(WORKER_SECRET)

    def test_account_commands_keep_existing_dispatch(self) -> None:
        with patch("cloud.session.CloudAccountManager") as manager_type:
            manager_type.return_value.status.return_value = {
                "base_url": "https://backend.example", "logged_in": False,
                "device_record_id": None,
            }
            code, stdout, stderr = self._run(["cloud", "status", "--json"])
        self.assertEqual((code, stderr), (0, ""))
        self.assertFalse(json.loads(stdout)["logged_in"])


if __name__ == "__main__":
    unittest.main()
