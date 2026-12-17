"""Tests for skill usage telemetry, the curator and backups."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from harness_core.skills.backups import SkillBackupManager, tree_sha256
from harness_core.skills.curator import CuratorConfig, SkillCurator
from harness_core.skills.retrieval import HybridLearningRetriever
from harness_core.skills.usage import SkillUsageStore


def _skill(root: Path, name: str, description: str = "does things", trigger: str = "task") -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\ntrigger: {trigger}\n---\n\nBody of {name}.\n",
        encoding="utf-8",
    )
    return directory


def _age(path: Path, days: int) -> None:
    timestamp = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    os.utime(path / "SKILL.md", (timestamp, timestamp))


# --- usage store -----------------------------------------------------------


def test_usage_store_records_and_persists(tmp_path: Path) -> None:
    db = tmp_path / "usage.db"
    store = SkillUsageStore(db)
    store.record("alpha", name="Alpha", root="/skills", event="used")
    store.record("alpha", event="verified", detail="hook ok")
    stats = store.stats("alpha")
    assert stats is not None and stats.use_count == 2 and stats.last_event == "verified"
    assert [item.skill_id for item in store.all_stats()] == ["alpha"]
    store.close()

    reopened = SkillUsageStore(db)
    try:
        assert reopened.stats("alpha").use_count == 2
    finally:
        reopened.close()


def test_usage_events_are_bounded(tmp_path: Path) -> None:
    store = SkillUsageStore(tmp_path / "usage.db")
    try:
        for _ in range(60):
            store.record("alpha")
        assert len(store.events("alpha", limit=100)) == 50
    finally:
        store.close()


def test_usage_archive_flag(tmp_path: Path) -> None:
    store = SkillUsageStore(tmp_path / "usage.db")
    try:
        store.record("alpha")
        store.mark_archived("alpha")
        assert store.stats("alpha").archived_at is not None
        store.mark_archived("alpha", False)
        assert store.stats("alpha").archived_at is None
    finally:
        store.close()


# --- curator ---------------------------------------------------------------


def _curator(tmp_path: Path, **config: object) -> tuple[SkillCurator, SkillUsageStore, SkillBackupManager]:
    root = tmp_path / "skills"
    root.mkdir(exist_ok=True)
    usage = SkillUsageStore(tmp_path / "usage.db")
    backups = SkillBackupManager(tmp_path / "backups")
    curator = SkillCurator(root, usage, backups, CuratorConfig(**config))
    return curator, usage, backups


def test_plan_marks_stale(tmp_path: Path) -> None:
    curator, usage, _ = _curator(tmp_path)
    try:
        _age(_skill(curator.skills_root, "old"), 40)
        kinds = {(action.kind, action.skill_id) for action in curator.plan()}
        assert ("mark_stale", "old") in kinds
        report = curator.apply()
        assert report.applied and not report.failed
        assert curator._state["old"]["stale"] is True
    finally:
        usage.close()


def test_plan_archives_and_backs_up(tmp_path: Path) -> None:
    curator, usage, backups = _curator(tmp_path)
    try:
        _age(_skill(curator.skills_root, "ancient"), 100)
        report = curator.apply()
        assert report.backup_id is not None
        assert not (curator.skills_root / "ancient").exists()
        archived = curator.archive_root / "ancient"
        assert (archived / "SKILL.md").is_file()
        assert backups.get(report.backup_id)["skills"][0]["id"] == "ancient"
        assert usage.stats("ancient").archived_at is not None
    finally:
        usage.close()


def test_dry_run_never_mutates(tmp_path: Path) -> None:
    curator, usage, backups = _curator(tmp_path)
    try:
        _age(_skill(curator.skills_root, "ancient"), 100)
        before = tree_sha256(curator.skills_root)
        report = curator.apply(dry_run=True)
        assert report.dry_run and report.actions and not report.applied
        assert tree_sha256(curator.skills_root) == before
        assert not curator.archive_root.exists()
        assert backups.list() == []
        assert not (curator.skills_root / ".curator-state.json").exists()
    finally:
        usage.close()


def test_reactivates_after_use(tmp_path: Path) -> None:
    curator, usage, _ = _curator(tmp_path)
    try:
        _age(_skill(curator.skills_root, "comeback"), 100)
        curator.apply()
        assert (curator.archive_root / "comeback").is_dir()
        usage.record("comeback", name="comeback")
        kinds = {(action.kind, action.skill_id) for action in curator.plan()}
        assert ("reactivate", "comeback") in kinds
        curator.apply()
        assert (curator.skills_root / "comeback").is_dir()
    finally:
        usage.close()


def test_consolidates_duplicates(tmp_path: Path) -> None:
    curator, usage, _ = _curator(tmp_path)
    try:
        _skill(curator.skills_root, "dup-a", description="same job")
        _skill(curator.skills_root, "dup-b", description="same job")
        usage.record("dup-a", name="dup-a")
        actions = [action for action in curator.plan() if action.kind == "consolidate"]
        assert len(actions) == 1
        assert actions[0].skill_id == "dup-b"
        assert actions[0].keeper == "dup-a"
        curator.apply(actions)
        archived = curator.archive_root / "dup-b"
        assert (archived / "SUPERSEDED_BY").read_text(encoding="utf-8").strip() == "dup-a"
    finally:
        usage.close()


# --- backups ---------------------------------------------------------------


def test_backup_restore_round_trip(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    original = _skill(root, "alpha")
    (original / "scripts").mkdir()
    (original / "scripts" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    digest = tree_sha256(original)
    backups = SkillBackupManager(tmp_path / "backups")
    snapshot = backups.snapshot([original], reason="test")
    (original / "SKILL.md").write_text("mutated\n", encoding="utf-8")
    restored = backups.restore(snapshot, skills_root=root, overwrite=True)
    assert restored == ["alpha"]
    assert tree_sha256(root / "alpha") == digest


def test_backup_refuses_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill = _skill(root, "alpha")
    (skill / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        SkillBackupManager(tmp_path / "backups").snapshot([skill])


def test_backup_detects_tampering(tmp_path: Path) -> None:
    skill = _skill(tmp_path / "skills", "alpha")
    backups = SkillBackupManager(tmp_path / "backups")
    snapshot = backups.snapshot([skill])
    stored = tmp_path / "backups" / snapshot / "skills" / "alpha" / "SKILL.md"
    stored.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        backups.restore(snapshot, skills_root=tmp_path / "restore")


def test_backup_prune_keeps_newest(tmp_path: Path) -> None:
    backups = SkillBackupManager(tmp_path / "backups")
    skill = _skill(tmp_path / "skills", "alpha")
    ids = []
    for index in range(4):
        ids.append(backups.snapshot([skill], reason=f"run{index}"))
        time.sleep(0.01)
    removed = backups.prune(keep=2)
    assert len(removed) == 2
    remaining = {item["id"] for item in backups.list()}
    assert remaining == set(ids[-2:])


# --- retrieval skips archived bundles --------------------------------------


def test_retriever_skips_hidden_archive_dirs(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    _skill(workspace / ".hex" / "skills", "visible")
    archived = workspace / ".hex" / "skills" / ".archive" / "old"
    archived.mkdir(parents=True)
    (archived / "SKILL.md").write_text("---\nname: old\n---\n", encoding="utf-8")
    retriever = HybridLearningRetriever(workspace_root=workspace, global_home=home)
    identifiers = {item["identifier"] for item in retriever._collect_skills()}
    assert "visible" in identifiers
    assert "old" not in identifiers


def test_executor_records_usage(tmp_path: Path) -> None:
    from harness_core.skills.executor import SkillExecutionEngine

    store = SkillUsageStore(tmp_path / "usage.db")
    try:
        engine = SkillExecutionEngine(default_workspace_root=tmp_path, usage_store=store)
        result = engine.run_skill_verification("true", skill_name="demo")
        assert result.passed
        stats = store.stats("demo")
        assert stats is not None
        assert stats.use_count == 1
        assert stats.last_event == "verified"
    finally:
        store.close()


def test_restore_reconciles_curator_state(tmp_path: Path) -> None:
    curator, usage, backups = _curator(tmp_path)
    try:
        _age(_skill(curator.skills_root, "ancient"), 100)
        report = curator.apply()
        restored = backups.restore(report.backup_id, skills_root=curator.skills_root)
        curator.mark_restored(restored)
        assert (curator.skills_root / "ancient").is_dir()
        assert not (curator.archive_root / "ancient").exists()
        assert curator._state["ancient"]["archived"] is False
        assert usage.stats("ancient").archived_at is None
    finally:
        usage.close()
