"""End-to-end tests for the skill curation CLI script."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts.skill_curate import main


class TestSkillCurateCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.skills = self.root / "skills"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _args(self) -> list[str]:
        return [
            "--root", str(self.skills),
            "--usage-db", str(self.root / "usage.db"),
            "--backup-dir", str(self.root / "backups"),
        ]

    def test_plan_and_status_on_an_empty_root(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(main(["plan", *self._args()]), 0)
            self.assertEqual(main(["status", *self._args()]), 0)
        self.assertIn("[]", buffer.getvalue())

    def test_apply_dry_run_changes_nothing(self) -> None:
        skill = self.skills / "old"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: old\ndescription: old skill.\n---\n\nBody\n", encoding="utf-8")
        os.utime(skill / "SKILL.md", (1, 1))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(main(["apply", "--dry-run", *self._args()]), 0)
        self.assertIn('"dryRun": true', buffer.getvalue())
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertFalse((self.root / "backups").exists())

    def test_apply_then_rollback(self) -> None:
        skill = self.skills / "old"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: old\ndescription: old skill.\n---\n\nBody\n", encoding="utf-8")
        os.utime(skill / "SKILL.md", (1, 1))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["apply", *self._args()]), 0)
        self.assertFalse(skill.exists())
        snapshot = next((self.root / "backups").iterdir()).name
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["rollback", "--snapshot", snapshot, "--force", *self._args()]), 0
            )
        self.assertTrue((skill / "SKILL.md").is_file())

    def test_rollback_of_an_unknown_snapshot_fails(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(main(["rollback", "--snapshot", "missing", *self._args()]), 1)
