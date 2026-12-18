"""Deterministic skill curator.

Plans lifecycle actions from usage evidence and filesystem state, then applies
them conservatively: archive instead of delete, always back up first, and a
dry run that is structurally incapable of mutating anything.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from harness_core.cognition.skillspector import parse_skill_frontmatter

from .backups import SkillBackupManager
from .usage import SkillUsageStats, SkillUsageStore

logger = logging.getLogger(__name__)

STATE_NAME = ".curator-state.json"
ARCHIVE_DIR = ".archive"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class SkillRecord:
    """One skill directory on disk plus its usage evidence."""

    skill_id: str
    name: str
    description: str
    trigger: str
    path: Path
    modified_at: datetime
    usage: SkillUsageStats | None = None

    @property
    def use_count(self) -> int:
        return self.usage.use_count if self.usage else 0

    def last_activity(self) -> datetime:
        return _parse_timestamp(self.usage.last_activity if self.usage else None) or self.modified_at


@dataclass(frozen=True)
class CuratorAction:
    """One planned lifecycle transition."""

    kind: str  # mark_stale | archive | reactivate | consolidate
    skill_id: str
    detail: str = ""
    keeper: str = ""


@dataclass(frozen=True)
class CuratorConfig:
    stale_after_days: int = 30
    archive_after_days: int = 90
    consolidate: bool = True


@dataclass
class CuratorReport:
    """Plan plus what a run actually did."""

    actions: list[CuratorAction] = field(default_factory=list)
    applied: list[CuratorAction] = field(default_factory=list)
    failed: list[tuple[CuratorAction, str]] = field(default_factory=list)
    dry_run: bool = False
    backup_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dryRun": self.dry_run,
            "backupId": self.backup_id,
            "actions": [vars(action) for action in self.actions],
            "applied": [vars(action) for action in self.applied],
            "failed": [{"action": vars(action), "error": error} for action, error in self.failed],
        }


class SkillCurator:
    """Plan and apply skill lifecycle transitions for one skills root."""

    def __init__(
        self,
        skills_root: Path | str,
        usage_store: SkillUsageStore | None = None,
        backup_manager: SkillBackupManager | None = None,
        config: CuratorConfig | None = None,
        archive_root: Path | str | None = None,
    ) -> None:
        self.skills_root = Path(skills_root)
        self.usage = usage_store
        self.backup_manager = backup_manager
        self.config = config or CuratorConfig()
        self.archive_root = Path(archive_root) if archive_root else self.skills_root / ARCHIVE_DIR
        self._state_path = self.skills_root / STATE_NAME
        self._state: dict[str, dict[str, Any]] = self._load_state()

    # -- state -------------------------------------------------------------

    def _load_state(self) -> dict[str, dict[str, Any]]:
        if not self._state_path.is_file():
            return {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable curator state %s: %s", self._state_path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self) -> None:
        self.skills_root.mkdir(parents=True, exist_ok=True)
        temporary = self._state_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self._state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, self._state_path)

    # -- scan / plan -------------------------------------------------------

    def scan(self) -> list[SkillRecord]:
        """Return every non-hidden skill directory under the root."""
        records: list[SkillRecord] = []
        if not self.skills_root.is_dir():
            return records
        for path in sorted(self.skills_root.iterdir()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            skill_md = path / "SKILL.md"
            if not skill_md.is_file():
                continue
            frontmatter: dict[str, Any] = {}
            try:
                frontmatter, _ = parse_skill_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
            except OSError as exc:
                logger.warning("Cannot read %s: %s", skill_md, exc)
            modified = datetime.fromtimestamp(skill_md.stat().st_mtime, tz=timezone.utc)
            records.append(
                SkillRecord(
                    skill_id=path.name,
                    name=str(frontmatter.get("name") or path.name),
                    description=str(frontmatter.get("description") or ""),
                    trigger=str(frontmatter.get("trigger") or ""),
                    path=path,
                    modified_at=modified,
                    usage=self.usage.stats(path.name) if self.usage else None,
                )
            )
        return records

    def _duplicate_actions(self, records: list[SkillRecord]) -> list[CuratorAction]:
        groups: dict[tuple[str, ...], list[SkillRecord]] = {}
        for record in records:
            if record.description.strip():
                key: tuple[str, ...] = ("desc", record.description.strip().lower(), record.trigger.strip().lower())
            else:
                key = ("name", record.name.strip().lower())
            groups.setdefault(key, []).append(record)
        actions: list[CuratorAction] = []
        for group in groups.values():
            if len(group) < 2:
                continue
            ranked = sorted(
                group,
                key=lambda record: (record.use_count, record.modified_at.timestamp()),
                reverse=True,
            )
            keeper = ranked[0]
            for duplicate in ranked[1:]:
                actions.append(
                    CuratorAction(
                        "consolidate",
                        duplicate.skill_id,
                        detail=f"duplicate of {keeper.skill_id}",
                        keeper=keeper.skill_id,
                    )
                )
        return actions

    def plan(self, now: datetime | None = None) -> list[CuratorAction]:
        """Return the deterministic action list for the current state."""
        moment = now or _now()
        actions: list[CuratorAction] = []
        records = self.scan()
        for record in records:
            state = self._state.get(record.skill_id, {})
            idle = moment - record.last_activity()
            if idle >= timedelta(days=self.config.archive_after_days):
                actions.append(
                    CuratorAction("archive", record.skill_id, detail=f"idle {idle.days}d >= {self.config.archive_after_days}d")
                )
            elif idle >= timedelta(days=self.config.stale_after_days) and not state.get("stale"):
                actions.append(
                    CuratorAction("mark_stale", record.skill_id, detail=f"idle {idle.days}d >= {self.config.stale_after_days}d")
                )
        for skill_id, state in self._state.items():
            if not state.get("archived"):
                continue
            archived_at = _parse_timestamp(state.get("archived_at"))
            usage = self.usage.stats(skill_id) if self.usage else None
            last_used = _parse_timestamp(usage.last_used_at if usage else None)
            if archived_at and last_used and last_used > archived_at:
                actions.append(CuratorAction("reactivate", skill_id, detail="used since archive"))
        if self.config.consolidate:
            actions.extend(self._duplicate_actions(records))
        return actions

    # -- apply -------------------------------------------------------------

    def apply(
        self,
        actions: list[CuratorAction] | None = None,
        *,
        dry_run: bool = False,
        reason: str = "curator",
    ) -> CuratorReport:
        """Execute a plan (or the given actions). Dry runs never mutate."""
        planned = list(self.plan() if actions is None else actions)
        if dry_run:
            return CuratorReport(actions=planned, dry_run=True)
        backup_id: str | None = None
        if self.backup_manager is not None:
            to_backup = [
                record.path
                for record in self.scan()
                if record.skill_id in {action.skill_id for action in planned if action.kind in ("archive", "consolidate")}
            ]
            if to_backup:
                backup_id = self.backup_manager.snapshot(to_backup, reason=reason)
        applied: list[CuratorAction] = []
        failed: list[tuple[CuratorAction, str]] = []
        for action in planned:
            try:
                self._apply_one(action)
            except (OSError, ValueError, KeyError) as exc:
                failed.append((action, str(exc)))
                continue
            applied.append(action)
        self._save_state()
        return CuratorReport(actions=planned, applied=applied, failed=failed, dry_run=False, backup_id=backup_id)

    def mark_restored(self, skill_ids: Iterable[str]) -> None:
        """Clear archive/stale state after a verified restore from backup.

        The superseded archive copy is removed only when the active copy
        exists, so a failed restore can never delete the last copy.
        """
        for skill_id in skill_ids:
            state = self._state.get(skill_id, {})
            archive_path = (
                Path(state["archive_path"]) if state.get("archive_path") else self.archive_root / skill_id
            )
            active = self.skills_root / skill_id
            if archive_path.is_dir() and active.is_dir():
                shutil.rmtree(archive_path)
            if state:
                state.update({"archived": False, "stale": False, "archive_path": None})
                state.pop("archived_at", None)
            if self.usage:
                self.usage.mark_archived(skill_id, False)
        self._save_state()

    MAX_CONSOLIDATION_SOURCE_CHARS = 20_000

    def _deterministic_merge(self, keeper_text: str, duplicates: list[tuple[str, str]]) -> str:
        """Merge without a model: keeper plus one section per duplicate body."""
        sections = [keeper_text.rstrip(), ""]
        for name, text in duplicates:
            body = text.split("---", 2)[-1].strip() if text.startswith("---") else text.strip()
            sections.append(f"## Consolidated from {name}\n\n{body[: self.MAX_CONSOLIDATION_SOURCE_CHARS // 4]}")
        return "\n".join(sections) + "\n"

    def _consolidation_prompt(self, keeper_id: str, keeper_text: str, duplicates: list[tuple[str, str]]) -> str:
        parts = [
            "You are consolidating duplicate HEX skills into one SKILL.md.",
            "Rules: keep YAML frontmatter (name, one-sentence description <= 60 characters, trigger,",
            "verify hooks); merge procedures, remove repetition, keep every verify: check.",
            "Return ONLY the merged SKILL.md content.",
            f"\n# Keeper: {keeper_id}\n{keeper_text[: self.MAX_CONSOLIDATION_SOURCE_CHARS]}",
        ]
        for name, text in duplicates:
            parts.append(f"\n# Duplicate: {name}\n{text[: self.MAX_CONSOLIDATION_SOURCE_CHARS // 4]}")
        return "\n".join(parts)

    def _validate_consolidated(self, text: Any) -> str:
        """Enforce the authoring invariants and the SkillSpector gate on merged text."""
        import tempfile

        from harness_core.cognition.skillspector import SkillSpectorScanner
        from harness_core.skills.compiler import normalize_skill_description, normalize_skill_name

        if not isinstance(text, str) or not text.strip().startswith("---"):
            raise ValueError("consolidated skill must start with YAML frontmatter")
        frontmatter, _body = parse_skill_frontmatter(text)
        name = normalize_skill_name(str(frontmatter.get("name") or ""))
        description = normalize_skill_description(str(frontmatter.get("description") or ""), name)
        if not name or not description:
            raise ValueError("consolidated skill needs a valid name and description")
        with tempfile.TemporaryDirectory(prefix="hex-consolidate-") as staging:
            (Path(staging) / "SKILL.md").write_text(text, encoding="utf-8")
            report = SkillSpectorScanner(None).scan_bundle(Path(staging))
        if report.gate_decision != "ALLOW":
            raise ValueError(f"consolidated skill failed the SkillSpector gate: {report.gate_decision}")
        return text

    def consolidate(
        self,
        keeper_id: str,
        duplicate_ids: list[str],
        *,
        model_caller: Callable[[str], str] | None = None,
        reason: str = "consolidate",
    ) -> dict[str, Any]:
        """Merge duplicates into one keeper and archive them with a pointer.

        A model caller (optional) produces the merged SKILL.md, which must pass
        the authoring invariants and the SkillSpector gate before any write.
        Backups run first; duplicates are archived, never deleted.
        """
        keeper_dir = self.skills_root / keeper_id
        keeper_md = keeper_dir / "SKILL.md"
        if not keeper_md.is_file():
            raise FileNotFoundError(f"keeper skill not found: {keeper_md}")
        duplicate_dirs: list[Path] = []
        for duplicate_id in duplicate_ids:
            if duplicate_id == keeper_id:
                continue
            path = self.skills_root / duplicate_id
            if not (path / "SKILL.md").is_file():
                raise FileNotFoundError(f"duplicate skill not found: {path}")
            duplicate_dirs.append(path)
        if not duplicate_dirs:
            raise ValueError("no duplicates to consolidate")

        keeper_text = keeper_md.read_text(encoding="utf-8")
        duplicate_texts = [
            (path.name, (path / "SKILL.md").read_text(encoding="utf-8")) for path in duplicate_dirs
        ]
        if model_caller is not None:
            merged = self._validate_consolidated(
                model_caller(self._consolidation_prompt(keeper_id, keeper_text, duplicate_texts))
            )
        else:
            merged = self._deterministic_merge(keeper_text, duplicate_texts)

        backup_id = None
        if self.backup_manager is not None:
            backup_id = self.backup_manager.snapshot([keeper_dir, *duplicate_dirs], reason=reason)
        temporary = keeper_md.with_suffix(".md.tmp")
        temporary.write_text(merged, encoding="utf-8")
        os.replace(temporary, keeper_md)

        stamp = _now().isoformat()
        archived: list[str] = []
        for path in duplicate_dirs:
            self._archive(path.name, stamp, superseded_by=keeper_id)
            archived.append(path.name)
        self._save_state()
        return {
            "keeper": keeper_id,
            "archived": archived,
            "backupId": backup_id,
            "model": model_caller is not None,
        }

    def _apply_one(self, action: CuratorAction) -> None:
        stamp = _now().isoformat()
        if action.kind == "mark_stale":
            state = self._state.setdefault(action.skill_id, {})
            state["stale"] = True
            state["stale_at"] = stamp
        elif action.kind == "archive":
            self._archive(action.skill_id, stamp)
        elif action.kind == "consolidate":
            self._archive(action.skill_id, stamp, superseded_by=action.keeper)
        elif action.kind == "reactivate":
            self._reactivate(action.skill_id)
        else:
            raise ValueError(f"unknown curator action: {action.kind}")

    def _archive(self, skill_id: str, stamp: str, superseded_by: str = "") -> None:
        source = self.skills_root / skill_id
        if not source.is_dir():
            raise FileNotFoundError(f"skill directory not found: {source}")
        self.archive_root.mkdir(parents=True, exist_ok=True)
        target = self.archive_root / skill_id
        if target.exists():
            raise FileExistsError(f"archive entry already exists: {target}")
        shutil.move(str(source), str(target))
        if superseded_by:
            (target / "SUPERSEDED_BY").write_text(superseded_by + "\n", encoding="utf-8")
        state = self._state.setdefault(skill_id, {})
        state.update({"archived": True, "archived_at": stamp, "archive_path": str(target)})
        state["superseded_by"] = superseded_by
        if self.usage:
            self.usage.mark_archived(skill_id, True)

    def _reactivate(self, skill_id: str) -> None:
        state = self._state.get(skill_id, {})
        source = Path(state.get("archive_path") or (self.archive_root / skill_id))
        if not source.is_dir():
            raise FileNotFoundError(f"archived skill not found: {source}")
        target = self.skills_root / skill_id
        if target.exists():
            raise FileExistsError(f"skill already active: {target}")
        shutil.move(str(source), str(target))
        state.update({"archived": False, "stale": False, "archive_path": None})
        state.pop("archived_at", None)
        if self.usage:
            self.usage.mark_archived(skill_id, False)
