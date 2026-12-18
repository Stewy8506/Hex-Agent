"""Integrity and standards tests for the bundled skills and their catalog."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from harness_core.cognition.skillspector import parse_skill_frontmatter
from harness_core.skills.backups import tree_sha256
from harness_core.skills.hub import SkillHub

from scripts.build_skill_catalog import build

ROOT = Path(__file__).resolve().parents[2]


class TestSkillCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog_path = ROOT / "skill-catalog.json"
        self.hub = SkillHub()

    def test_catalog_loads_and_is_deterministic(self) -> None:
        index = self.hub.load_index(self.catalog_path)
        self.assertTrue(index.skills)
        committed = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        self.assertEqual(
            build(),
            committed,
            "skill-catalog.json is stale; run scripts/build_skill_catalog.py",
        )

    def test_every_entry_is_pinned_to_disk(self) -> None:
        index = self.hub.load_index(self.catalog_path)
        for name, entry in index.skills.items():
            source = ROOT / entry.source
            self.assertTrue(source.is_dir(), name)
            self.assertEqual(tree_sha256(source), entry.sha256, f"{name} digest mismatch")

    def test_bundled_skills_meet_authoring_standards(self) -> None:
        for path in sorted((ROOT / "skills").rglob("SKILL.md")):
            frontmatter, _ = parse_skill_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            name = str(frontmatter.get("name") or "").strip()
            description = str(frontmatter.get("description") or "")
            self.assertTrue(name, path)
            self.assertLessEqual(len(description), 60, f"{path}: description too long")
            self.assertTrue(description.endswith("."), f"{path}: description must end with a period")
