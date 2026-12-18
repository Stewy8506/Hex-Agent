#!/usr/bin/env python3
"""Regenerate skill-catalog.json from the bundled skills (pinned by tree digest).

Run from the repository root after adding or editing a bundled skill:

    python scripts/build_skill_catalog.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from harness_core.cognition.skillspector import parse_skill_frontmatter
from harness_core.skills.backups import tree_sha256

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "skill-catalog.json"


def build() -> dict:
    """Build the catalog deterministically (unique names, sorted)."""
    entries: dict[str, dict] = {}
    for path in sorted((ROOT / "skills").rglob("SKILL.md")):
        bundle = path.parent
        frontmatter, _ = parse_skill_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
        name = str(frontmatter.get("name") or bundle.name).strip().lower()
        if not name or name in entries:
            continue
        entries[name] = {
            "name": name,
            "description": str(frontmatter.get("description") or "")[:200],
            "source": bundle.relative_to(ROOT).as_posix(),
            "sha256": tree_sha256(bundle),
            "tags": ["bundled"],
        }
    return {"version": 1, "skills": [entries[name] for name in sorted(entries)]}


def main() -> int:
    catalog = build()
    CATALOG.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {CATALOG} ({len(catalog['skills'])} skills)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
