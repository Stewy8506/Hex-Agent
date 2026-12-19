"""Tests for Git autopilot slugging, PR summaries, transport and branches."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness_core.capabilities.git_autopilot import (
    GitAutopilot,
    GitAutopilotConfig,
    MockGitHubTransport,
)


class TestSlugify(unittest.TestCase):
    def test_slugify(self) -> None:
        self.assertEqual(GitAutopilot.slugify("Fix the Auth Bug!"), "fix-the-auth-bug")
        self.assertEqual(GitAutopilot.slugify("   "), "task")
        self.assertEqual(GitAutopilot.slugify("a" * 50, max_length=10), "a" * 10)
        # Truncation backs off to a hyphen boundary.
        self.assertEqual(GitAutopilot.slugify("alpha beta gamma delta", max_length=16), "alpha-beta")
        self.assertEqual(GitAutopilot.slugify("keep-it-all", max_length=0), "keep-it-all")


class TestPrSummary(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.autopilot = GitAutopilot(
            Path(self._tmp.name),
            config=GitAutopilotConfig(repo_slug="acme/hex"),
            transport=MockGitHubTransport(),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_summary_includes_ast_impact_and_proof(self) -> None:
        proof = {
            "verification_results": {
                "status": "passed",
                "diff_sha256": "abc123",
                "tree_sha256": "tree456",
                "exit_code": 0,
                "pinned_tests": ["tests/test_a.py"],
                "runtime_digest": "rt-1",
                "ledger_signature": "sig-" + "0" * 40,
            },
            "ast_impact": {
                "modified_symbols": ["login"],
                "hop1_dependents": ["router"],
                "impacted_tests": ["tests/test_login.py"],
            },
        }
        body = self.autopilot.generate_pr_summary("tsk_1", "Fix login", proof_bundle=proof)
        self.assertIn("## 🤖 HEX Automated Pull Request", body)
        self.assertIn("Fix login", body)
        self.assertIn("`login`", body)
        self.assertIn("`router`", body)
        self.assertIn("`tests/test_login.py`", body)
        self.assertIn("✅ Passed", body)

    def test_summary_parses_json_strings_and_tolerates_garbage(self) -> None:
        proof = {
            "ast_impact": json.dumps({"modified_files": ["a.py"]}),
            "verification_results": "{broken",
        }
        body = self.autopilot.generate_pr_summary("tsk_1", "Goal", proof_bundle=proof)
        self.assertIn("a.py", body)
        empty = self.autopilot.generate_pr_summary("tsk_1", "Goal")
        self.assertIn("N/A", empty)

    def test_create_pull_request_delegates_to_the_transport(self) -> None:
        result = self.autopilot.create_pull_request("hex/branch", "Title", "Body")
        self.assertTrue(result["ok"])
        self.assertEqual(result["repo_slug"], "acme/hex")
        self.assertEqual(result["head"], "hex/branch")
        self.assertEqual(result["base"], "main")

    def test_mock_transport_comment_and_fetch(self) -> None:
        transport = self.autopilot.transport
        comment = transport.post_issue_comment("acme/hex", 7, "hello")
        self.assertEqual(comment["issue_number"], 7)
        fetched = transport.get_pull_request("acme/hex", 7)
        self.assertEqual(fetched["number"], 7)
        self.assertEqual(fetched["state"], "open")


class TestGitBranch(unittest.TestCase):
    def test_create_task_branch_in_real_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, timeout=60)
            (root / "a.txt").write_text("x", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True, timeout=60)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init"],
                check=True,
                timeout=60,
            )
            autopilot = GitAutopilot(root, config=GitAutopilotConfig(), transport=MockGitHubTransport())
            branch = autopilot.create_task_branch("task_abc123", "Fix the auth bug")
            self.assertTrue(branch.startswith("hex/task-abc123"), branch)
            current = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            ).stdout.strip()
            self.assertEqual(current, branch)
