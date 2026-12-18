"""Validate the desktop capability matrix against the shipped surfaces."""

from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path

from harness_core.client.acp import _SUPPORTED_METHODS
from harness_core.client.cli import build_parser
from harness_core.client.server import HarnessAPIApp
from harness_core.core.orchestrator import HarnessOrchestrator

REPO_ROOT = Path(__file__).resolve().parents[2]
MATRIX_PATH = REPO_ROOT / "docs" / "development" / "hermes-parity" / "desktop-capability-matrix.json"

# Feature keys taken from the Hermes desktop user guide.
HERMES_DESKTOP_FEATURES = {
    "chat",
    "status_bar",
    "fonts",
    "repository_discovery",
    "model_choice",
    "subagent_models",
    "file_browser",
    "artifacts",
    "windows_tabs_panes",
    "interface_mode",
    "minimize_to_tray",
    "terminal",
    "live_subagents",
    "git_review_worktrees",
    "memory_graph",
    "quick_entry",
    "voice",
    "hud_mode",
    "phone_access",
    "multi_gateway_switching",
    "terminal_in_webapp",
}
ALLOWED_STATUS = {"parity", "partial", "not-applicable", "deferred"}
ALLOWED_HOME = {"web", "tui", "console", "cli", "acp", "desktop-sibling", "not-applicable", "deferred"}
ALLOWED_EVIDENCE = {"http", "acp", "cli", "reason", "test"}


class TestDesktopCapabilityMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.matrix = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
        cls.rows = {row["feature"]: row for row in cls.matrix["features"]}
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        workspace = root / "workspace"
        workspace.mkdir()
        cls.orch = HarnessOrchestrator(root / "data", default_workspace=workspace)
        cls.app = HarnessAPIApp(cls.orch, auth_token="matrix-token")
        cls.headers = {"X-Worker-Token": "matrix-token"}
        _, task, _ = cls.app.handle_request(
            "POST",
            "/v1/tasks",
            body={"goal": "matrix", "auto_execute": False},
            headers=cls.headers,
        )
        cls.task_id = task["task_id"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_covers_every_hermes_desktop_feature(self) -> None:
        self.assertEqual(set(self.rows), HERMES_DESKTOP_FEATURES)

    def test_rows_are_well_formed(self) -> None:
        for row in self.rows.values():
            self.assertIn(row["status"], ALLOWED_STATUS, row["feature"])
            self.assertIn(row["hexHome"], ALLOWED_HOME, row["feature"])
            evidence = row.get("evidence")
            if evidence is None:
                self.assertTrue(str(row.get("reason") or "").strip(), row["feature"])
                continue
            self.assertIn(evidence["type"], ALLOWED_EVIDENCE, row["feature"])
            if row["status"] in ("partial", "deferred", "not-applicable"):
                self.assertTrue(str(row.get("reason") or "").strip(), row["feature"])

    def test_http_evidence_resolves(self) -> None:
        for row in self.rows.values():
            evidence = row.get("evidence")
            if not evidence or evidence["type"] != "http":
                continue
            path = evidence["value"].replace("{task_id}", self.task_id)
            status, _, _ = self.app.handle_request("GET", path, headers=self.headers)
            self.assertNotIn(int(status), (404, 405), f"{row['feature']}: {path} -> {status}")

    def test_acp_evidence_is_a_supported_method(self) -> None:
        for row in self.rows.values():
            evidence = row.get("evidence")
            if evidence and evidence["type"] == "acp":
                self.assertIn(evidence["value"], _SUPPORTED_METHODS, row["feature"])

    def test_cli_evidence_is_a_registered_command(self) -> None:
        parser = build_parser()
        subparsers = next(
            action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
        )
        for row in self.rows.values():
            evidence = row.get("evidence")
            if evidence and evidence["type"] == "cli":
                self.assertIn(evidence["value"], subparsers.choices, row["feature"])
