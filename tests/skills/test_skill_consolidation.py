"""Tests for skill consolidation (deterministic and LLM-assisted)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness_core.skills.backups import SkillBackupManager
from harness_core.skills.curator import SkillCurator


def _skill(root: Path, name: str, description: str = "does a thing", body: str = "Body.") -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\ntrigger: task\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return directory


class TestConsolidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "skills"
        self.root.mkdir()
        self.backups = SkillBackupManager(self.base / "backups")
        self.curator = SkillCurator(self.root, backup_manager=self.backups)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_deterministic_merge_archives_duplicates_with_pointer(self) -> None:
        _skill(self.root, "keeper", body="Keeper procedure.")
        _skill(self.root, "dup-a", body="Duplicate A procedure.")
        _skill(self.root, "dup-b", body="Duplicate B procedure.")
        report = self.curator.consolidate("keeper", ["dup-a", "dup-b"])
        self.assertFalse(report["model"])
        self.assertIsNotNone(report["backupId"])
        merged = (self.root / "keeper" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Keeper procedure.", merged)
        self.assertIn("Consolidated from dup-a", merged)
        self.assertIn("Duplicate B procedure.", merged)
        for duplicate in ("dup-a", "dup-b"):
            self.assertFalse((self.root / duplicate).exists())
            pointer = self.curator.archive_root / duplicate / "SUPERSEDED_BY"
            self.assertEqual(pointer.read_text(encoding="utf-8").strip(), "keeper")

    def test_llm_merge_uses_validated_output(self) -> None:
        _skill(self.root, "keeper")
        _skill(self.root, "dup-a")
        merged_text = (
            "---\nname: keeper\ndescription: Merged skill description.\ntrigger: task\n---\n\nMerged body.\n"
        )
        prompts: list[str] = []

        def caller(prompt: str) -> str:
            prompts.append(prompt)
            return merged_text

        report = self.curator.consolidate("keeper", ["dup-a"], model_caller=caller)
        self.assertTrue(report["model"])
        self.assertEqual((self.root / "keeper" / "SKILL.md").read_text(encoding="utf-8"), merged_text)
        self.assertIn("consolidating duplicate HEX skills", prompts[0])

    def test_llm_invalid_output_is_rejected_without_writes(self) -> None:
        _skill(self.root, "keeper")
        _skill(self.root, "dup-a")
        before = (self.root / "keeper" / "SKILL.md").read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            self.curator.consolidate("keeper", ["dup-a"], model_caller=lambda prompt: "no frontmatter here")
        self.assertEqual((self.root / "keeper" / "SKILL.md").read_text(encoding="utf-8"), before)
        self.assertTrue((self.root / "dup-a").exists())

    def test_missing_keeper_or_duplicate_raises(self) -> None:
        _skill(self.root, "keeper")
        with self.assertRaises(FileNotFoundError):
            self.curator.consolidate("missing", ["keeper"])
        with self.assertRaises(FileNotFoundError):
            self.curator.consolidate("keeper", ["missing"])

    def test_no_duplicates_raises(self) -> None:
        _skill(self.root, "keeper")
        with self.assertRaises(ValueError):
            self.curator.consolidate("keeper", [])
