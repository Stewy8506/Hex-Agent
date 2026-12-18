"""Error and edge-path tests for the cloud task client."""

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest.mock import patch

from cloud.cloud_tasks import (
    CloudTaskClient,
    CloudTaskError,
    clear_worker_api_key,
    load_worker_api_key,
    store_worker_api_key,
    validate_encrypted_ref,
    validate_task_id,
)

BASE = "https://cloud.example"
WORKER_KEY = "worker-key-0123456789"
PAYLOAD_REF = "r2://bucket/path/payload.enc"


class FakeSecretStore:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def store(self, service: str, account: str, secret: str) -> None:
        self.data[(service, account)] = secret

    def get(self, service: str, account: str) -> str | None:
        return self.data.get((service, account))

    def delete(self, service: str, account: str) -> bool:
        return self.data.pop((service, account), None) is not None


def _client(*, token: str | None = "tok", worker_key: str | None = WORKER_KEY) -> CloudTaskClient:
    return CloudTaskClient(
        BASE,
        access_token_provider=(lambda: token) if token != "UNSET" else None,
        worker_api_key=worker_key,
    )


class TestValidators(unittest.TestCase):
    def test_encrypted_refs(self) -> None:
        self.assertEqual(validate_encrypted_ref(PAYLOAD_REF), PAYLOAD_REF)
        for bad in ("http://bucket/key", "r2://", "r2://bucket/../escape", "r2://bucket//double", 42):
            with self.assertRaises(ValueError, msg=str(bad)):
                validate_encrypted_ref(bad)

    def test_task_ids(self) -> None:
        self.assertEqual(validate_task_id("tsk_abc-123"), "tsk_abc-123")
        for bad in ("", "has space", "bad/slash", "x" * 129, None):
            with self.assertRaises(ValueError, msg=str(bad)):
                validate_task_id(bad)

    def test_base_url_validation(self) -> None:
        for bad in ("ftp://cloud.example", "https://user:pass@cloud.example", "https://cloud.example?x=1"):
            with self.assertRaises(ValueError, msg=bad):
                CloudTaskClient(bad)

    def test_worker_key_store_round_trip(self) -> None:
        store = FakeSecretStore()
        store_worker_api_key(WORKER_KEY, store=store)
        self.assertEqual(load_worker_api_key(store=store), WORKER_KEY)
        clear_worker_api_key(store=store)
        self.assertIsNone(load_worker_api_key(store=store))
        with self.assertRaises(ValueError):
            store_worker_api_key("short", store=store)
        with self.assertRaises(ValueError):
            store_worker_api_key("has whitespace inside", store=store)


class TestRequestGuards(unittest.TestCase):
    def test_missing_session_raises(self) -> None:
        client = _client(token="UNSET")
        with self.assertRaises(CloudTaskError):
            client.list_tasks()

    def test_empty_token_raises(self) -> None:
        with self.assertRaises(CloudTaskError):
            _client(token=None).list_tasks()

    def test_worker_call_without_key_raises(self) -> None:
        with self.assertRaises(CloudTaskError):
            _client(worker_key=None).claim_task()

    def test_http_error_is_mapped_without_body(self) -> None:
        client = _client()
        error = urllib.error.HTTPError(BASE, 500, "boom", {}, None)
        with patch.object(client._client, "_request_json", side_effect=error):
            with self.assertRaises(CloudTaskError) as ctx:
                client.list_tasks()
        self.assertIn("HTTP 500", str(ctx.exception))

    def test_network_error_is_mapped(self) -> None:
        client = _client()
        with patch.object(client._client, "_request_json", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(CloudTaskError) as ctx:
                client.list_tasks()
        self.assertIn("Cannot reach", str(ctx.exception))

    def test_invalid_json_is_mapped(self) -> None:
        client = _client()
        with patch.object(client._client, "_request_json", side_effect=json.JSONDecodeError("bad", "x", 0)):
            with self.assertRaises(CloudTaskError) as ctx:
                client.list_tasks()
        self.assertIn("invalid response", str(ctx.exception))


class TestTaskMethods(unittest.TestCase):
    def test_submit_task_validation_and_success(self) -> None:
        client = _client()
        with self.assertRaises(ValueError):
            client.submit_task(PAYLOAD_REF, priority="urgent")
        with self.assertRaises(ValueError):
            client.submit_task(PAYLOAD_REF, allow_network="yes")
        with self.assertRaises(ValueError):
            client.submit_task(PAYLOAD_REF, max_tokens=0)
        with patch.object(client._client, "_request_json", return_value={"task_id": "tsk_1"}) as request:
            self.assertEqual(client.submit_task(PAYLOAD_REF), {"task_id": "tsk_1"})
        self.assertEqual(request.call_args.args[0], "/v1/cloud-tasks")
        self.assertEqual(request.call_args.args[1]["encrypted_payload_ref"], PAYLOAD_REF)

    def test_empty_response_is_an_error(self) -> None:
        client = _client()
        with patch.object(client._client, "_request_json", return_value=None):
            with self.assertRaises(CloudTaskError):
                client.get_task("tsk_1")

    def test_list_tasks_rejects_bad_shape(self) -> None:
        client = _client()
        with patch.object(client._client, "_request_json", return_value={"tasks": "nope"}):
            with self.assertRaises(CloudTaskError):
                client.list_tasks()

    def test_claim_task_none_and_task(self) -> None:
        client = _client()
        with patch.object(client._client, "_request_json", return_value=None):
            self.assertIsNone(client.claim_task())
        with patch.object(client._client, "_request_json", return_value={"task": {"task_id": "tsk_1"}}):
            self.assertEqual(client.claim_task(lease_seconds=30), {"task_id": "tsk_1"})
        with self.assertRaises(ValueError):
            client.claim_task(lease_seconds=1)

    def test_worker_validations(self) -> None:
        client = _client()
        with self.assertRaises(ValueError):
            client.heartbeat_task("tsk_1", status="NOPE")
        with self.assertRaises(ValueError):
            client.fail_task("tsk_1", error_code="CUSTOM")


class TestEventStream(unittest.TestCase):
    def _events(self, client: CloudTaskClient, events: list[tuple[str, str]]):
        with patch.object(client._client, "_iter_sse", return_value=iter(events)):
            return list(client.iter_task_events(max_seconds=10))

    def test_filters_and_bounds_event_fields(self) -> None:
        client = _client()
        payload = json.dumps(
            {"task_id": "tsk_1", "status": "RUNNING", "updated_at": "now", "secret": "leak", "priority": 1}
        )
        events = self._events(client, [("task.state", payload), ("other", "{}")])
        self.assertEqual(
            events, [{"task_id": "tsk_1", "status": "RUNNING", "updated_at": "now", "priority": 1}]
        )

    def test_invalid_event_payloads_raise(self) -> None:
        client = _client()
        with self.assertRaises(CloudTaskError):
            self._events(client, [("task.state", "{not json")])
        with self.assertRaises(CloudTaskError):
            self._events(client, [("task.state", json.dumps({"task_id": "tsk_1"}))])
        with self.assertRaises(CloudTaskError):
            self._events(client, [("task.state", json.dumps(["not", "an", "object"]))])

    def test_stream_requires_a_token(self) -> None:
        with self.assertRaises(CloudTaskError):
            list(_client(token=None).iter_task_events())

    def test_http_error_during_stream(self) -> None:
        client = _client()
        error = urllib.error.HTTPError(BASE, 401, "unauthorized", {}, None)
        with patch.object(client._client, "_iter_sse", side_effect=error):
            with self.assertRaises(CloudTaskError) as ctx:
                list(client.iter_task_events())
        self.assertIn("HTTP 401", str(ctx.exception))
