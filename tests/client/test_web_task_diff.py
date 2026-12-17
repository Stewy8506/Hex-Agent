"""Tests for the task-diff endpoint and dashboard streaming wiring."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.client.dashboard import DASHBOARD_HTML
from harness_core.client.server import HarnessAPIApp
from harness_core.core.orchestrator import HarnessOrchestrator


class TestTaskDiffEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.orch = HarnessOrchestrator(self.temp_dir.name)
        self.app = HarnessAPIApp(self.orch)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_task(self) -> str:
        status, payload, _ = self.app.handle_request(
            "POST", "/v1/tasks", body={"goal": "diff me", "auto_execute": False}
        )
        self.assertEqual(status, 201)
        return str(payload["task_id"])

    def test_diff_route_requires_known_task(self) -> None:
        status, _, _ = self.app.handle_request("GET", "/v1/tasks/tsk_missing/diff")
        self.assertEqual(status, 404)

    def test_diff_route_returns_task_diff(self) -> None:
        task_id = self._create_task()
        with patch.object(self.app, "_task_diff", return_value="the-diff"):
            status, payload, _ = self.app.handle_request("GET", f"/v1/tasks/{task_id}/diff")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"task_id": task_id, "diff": "the-diff"})

    def test_task_diff_uses_checkpoint_and_latest_attempt(self) -> None:
        base = Path(self.temp_dir.name) / "base"
        attempt = Path(self.temp_dir.name) / "attempt"
        base.mkdir()
        attempt.mkdir()
        with (
            patch.object(
                self.orch.ledger, "get_latest_checkpoint", return_value={"snapshot_path": str(base)}
            ),
            patch.object(self.orch.ledger, "list_attempts", return_value=[{"workspace_path": str(attempt)}]),
            patch("harness_core.client.server.compute_workspace_diff", return_value="diff-text") as diff,
        ):
            self.assertEqual(self.app._task_diff("tsk_x"), "diff-text")
            diff.assert_called_once_with(str(base), str(attempt))

    def test_task_diff_empty_without_attempts(self) -> None:
        with patch.object(self.orch.ledger, "list_attempts", return_value=[]):
            self.assertEqual(self.app._task_diff("tsk_x"), "")

    def test_dashboard_wires_sse_and_diff_view(self) -> None:
        self.assertIn("EventSource", DASHBOARD_HTML)
        self.assertIn("diffView", DASHBOARD_HTML)
        self.assertIn("subscribeTaskEvents", DASHBOARD_HTML)
