"""Tests for web diff-review comments, models, config and process routes."""

from __future__ import annotations

import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path

from harness_core.client.server import HarnessAPIApp
from harness_core.core.orchestrator import HarnessOrchestrator
from harness_core.storage.db import LedgerStore

from harness_core.config_loader import parse_config_yaml

TOKEN = "s3cret-token"


class TestCommentsAndSettings(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.orch = HarnessOrchestrator(self.root / "data", default_workspace=self.workspace)
        self.app = HarnessAPIApp(self.orch, auth_token=TOKEN)
        self.headers = {"X-Worker-Token": TOKEN}
        status, task, _ = self.app.handle_request(
            "POST",
            "/v1/tasks",
            body={"goal": "comments", "auto_execute": False},
            headers=self.headers,
        )
        self.assertEqual(status, HTTPStatus.CREATED)
        self.task_id = task["task_id"]

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # -- comments ---------------------------------------------------------

    def test_comment_crud_round_trip(self) -> None:
        status, comment, _ = self.app.handle_request(
            "POST",
            f"/v1/tasks/{self.task_id}/comments",
            body={"body": "Looks risky", "file": "agent/x.py", "line": 12},
            headers=self.headers,
        )
        self.assertEqual(status, HTTPStatus.CREATED)
        self.assertEqual(comment["body"], "Looks risky")
        self.assertEqual(comment["line"], 12)

        status, payload, _ = self.app.handle_request(
            "GET", f"/v1/tasks/{self.task_id}/comments", headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual([item["comment_id"] for item in payload["comments"]], [comment["comment_id"]])

        status, _, _ = self.app.handle_request(
            "DELETE", f"/v1/comments/{comment['comment_id']}", headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.OK)
        status, _, _ = self.app.handle_request(
            "DELETE", f"/v1/comments/{comment['comment_id']}", headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.NOT_FOUND)

    def test_comments_persist_across_connections(self) -> None:
        self.app.handle_request(
            "POST", f"/v1/tasks/{self.task_id}/comments", body={"body": "persist"}, headers=self.headers
        )
        second = LedgerStore(self.orch.ledger.db_path)
        try:
            self.assertEqual([item["body"] for item in second.list_task_comments(self.task_id)], ["persist"])
        finally:
            second.close()

    def test_comment_validation(self) -> None:
        status, _, _ = self.app.handle_request(
            "POST", f"/v1/tasks/{self.task_id}/comments", body={}, headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)
        status, _, _ = self.app.handle_request(
            "POST", "/v1/tasks/tsk_missing/comments", body={"body": "x"}, headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.NOT_FOUND)
        status, _, _ = self.app.handle_request(
            "POST", f"/v1/tasks/{self.task_id}/comments", body={"body": "x" * 5000}, headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)

    # -- models / config / processes --------------------------------------

    def test_models_endpoint(self) -> None:
        status, payload, _ = self.app.handle_request("GET", "/v1/models", headers=self.headers)
        self.assertEqual(status, HTTPStatus.OK)
        ids = [provider["id"] for provider in payload["providers"]]
        self.assertIn("openrouter", ids)
        self.assertEqual(len(ids), 55)

    def test_config_get_and_put(self) -> None:
        status, payload, _ = self.app.handle_request("GET", "/v1/config", headers=self.headers)
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIsInstance(payload["config"], dict)

        status, payload, _ = self.app.handle_request(
            "PUT",
            "/v1/config",
            body={"provider": "openrouter", "model": "anthropic/claude-3.7-sonnet"},
            headers=self.headers,
        )
        self.assertEqual(status, HTTPStatus.OK)
        self.assertTrue(payload["saved"])
        stored = parse_config_yaml(self.workspace / ".hex" / "config.yaml")
        self.assertEqual(stored["model"]["cloud_provider"], "openrouter")
        self.assertEqual(stored["model"]["cloud_model_id"], "anthropic/claude-3.7-sonnet")

        status, _, _ = self.app.handle_request(
            "PUT", "/v1/config", body={"provider": "nope", "model": "x"}, headers=self.headers
        )
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)

    def test_processes_endpoint(self) -> None:
        status, payload, _ = self.app.handle_request("GET", "/v1/processes", headers=self.headers)
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIsInstance(payload["processes"], list)
        status, _, _ = self.app.handle_request("GET", "/v1/processes/proc_missing/output", headers=self.headers)
        self.assertEqual(status, HTTPStatus.NOT_FOUND)

    # -- auth and audit ----------------------------------------------------

    def test_new_routes_require_auth(self) -> None:
        for method, path in (
            ("GET", "/v1/models"),
            ("GET", "/v1/config"),
            ("GET", "/v1/processes"),
            ("PUT", "/v1/config"),
            ("POST", f"/v1/tasks/{self.task_id}/comments"),
            ("DELETE", "/v1/comments/cmt_x"),
        ):
            status, _, _ = self.app.handle_request(method, path)
            self.assertEqual(status, HTTPStatus.UNAUTHORIZED, (method, path))

    def test_comment_mutation_is_audited(self) -> None:
        self.app.handle_request(
            "POST", f"/v1/tasks/{self.task_id}/comments", body={"body": "x"}, headers=self.headers
        )
        entry = self.app._audit_log().entries()[0]
        self.assertEqual(entry["route"], f"/v1/tasks/{self.task_id}/comments")
        self.assertEqual(entry["method"], "POST")

    def test_audit_limit_validation(self) -> None:
        status, _, _ = self.app.handle_request("GET", "/v1/audit?limit=abc", headers=self.headers)
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)
        status, payload, _ = self.app.handle_request("GET", "/v1/audit?limit=5", headers=self.headers)
        self.assertEqual(status, HTTPStatus.OK)
        self.assertIn("entries", payload)

    def test_comment_line_must_be_non_negative(self) -> None:
        status, _, _ = self.app.handle_request(
            "POST",
            f"/v1/tasks/{self.task_id}/comments",
            body={"body": "x", "line": -1},
            headers=self.headers,
        )
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)

    def test_unknown_comment_delete(self) -> None:
        status, _, _ = self.app.handle_request("DELETE", "/v1/comments/cmt_missing", headers=self.headers)
        self.assertEqual(status, HTTPStatus.NOT_FOUND)
