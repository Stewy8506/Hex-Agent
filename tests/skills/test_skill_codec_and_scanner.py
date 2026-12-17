"""Regression tests for the skill frontmatter codec and SkillSpector hashing/containment."""

from __future__ import annotations

from pathlib import Path

import pytest
from harness_core.cognition.skillspector import (
    SkillSpectorScanner,
    compute_bundle_sha256,
    parse_skill_frontmatter,
)
from harness_core.skills.compiler import format_frontmatter_yaml


def _bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "SKILL.md").write_text("---\nname: demo\n---\n\nbody\n", encoding="utf-8")
    return bundle


# --- frontmatter codec -----------------------------------------------------


def test_frontmatter_round_trip_preserves_scalars_lists_and_blocks() -> None:
    meta = {
        "name": "pdf-tools",
        "description": "Extract and merge PDFs; handles [edge] cases: yes",
        "version": "0.1.0",
        "enabled": True,
        "count": 3,
        "tags": ["pdf", "merge"],
        "verify": {"hook": "pytest -q", "timeout": 30},
        "notes": "line one\nline two",
    }
    document = format_frontmatter_yaml(meta) + "\n\nbody text\n"
    parsed, body = parse_skill_frontmatter(document)
    assert parsed == meta
    assert body == "body text"


@pytest.mark.parametrize("value", ["[not a list]", "yes", "line1\nline2", "a: b # c"])
def test_special_strings_stay_strings(value: str) -> None:
    document = format_frontmatter_yaml({"description": value}) + "\n\nbody\n"
    parsed, _ = parse_skill_frontmatter(document)
    assert parsed["description"] == value


def test_malformed_frontmatter_fails_closed() -> None:
    parsed, body = parse_skill_frontmatter("---\n: bad: [unclosed\n---\n\nbody\n")
    assert parsed == {}
    assert body == "body"


def test_oversized_frontmatter_rejected() -> None:
    document = "---\ndescription: " + "x" * 70_000 + "\n---\n\nbody\n"
    parsed, body = parse_skill_frontmatter(document)
    assert parsed == {}
    assert body == "body"


def test_yaml_alias_bomb_rejected() -> None:
    lines = ["---", "anchor: &a [1, 2, 3]", *[f"ref{i}: *a" for i in range(120)]]
    document = "\n".join(lines) + "\n---\n\nbody\n"
    parsed, body = parse_skill_frontmatter(document)
    assert parsed == {}
    assert body == "body"


def test_block_scalar_frontmatter_parses() -> None:
    document = "---\ndescription: |\n  first line\n  second line\n---\n\nbody\n"
    parsed, _ = parse_skill_frontmatter(document)
    assert parsed["description"] == "first line\nsecond line\n"


# --- bundle hashing --------------------------------------------------------


def test_bundle_hash_changes_when_directory_symlink_retargets(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    for name in ("a", "b"):
        target = tmp_path / name
        target.mkdir()
        (target / "same.txt").write_text("identical content", encoding="utf-8")
    link = bundle / "linked"
    link.symlink_to(tmp_path / "a", target_is_directory=True)
    first = compute_bundle_sha256(bundle)
    link.unlink()
    link.symlink_to(tmp_path / "b", target_is_directory=True)
    assert compute_bundle_sha256(bundle) != first


# --- symlink containment ---------------------------------------------------


def test_symlink_escape_detected_for_sibling_prefix(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    evil = tmp_path / "bundle_evil"  # string prefix of bundle, not inside it
    evil.mkdir()
    (evil / "payload.txt").write_text("secret", encoding="utf-8")
    (bundle / "escape").symlink_to(evil, target_is_directory=True)
    report = SkillSpectorScanner(None).scan_bundle(bundle)
    assert "SS-FS-SYMLINK" in {rule.get("rule_id") for rule in report.matched_rules}


def test_symlink_inside_bundle_not_flagged(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    (bundle / "scripts").mkdir()
    (bundle / "scripts" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    (bundle / "alias").symlink_to(bundle / "scripts", target_is_directory=True)
    report = SkillSpectorScanner(None).scan_bundle(bundle)
    assert "SS-FS-SYMLINK" not in {rule.get("rule_id") for rule in report.matched_rules}
