"""Skill bundle backups with integrity-verified restore.

Backups are plain directory copies under a snapshot root with a manifest that
records the origin and a deterministic tree digest per skill. Restore verifies
the digest before copying anything back.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"


def tree_sha256(root: Path | str) -> str:
    """Deterministic digest over a directory tree (relative path + content)."""
    root = Path(root)
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        digest.update(f"FILE:{rel}:".encode())
        digest.update(path.read_bytes())
        digest.update(b"\n")
    return digest.hexdigest()


def _reject_symlinks(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"refusing to back up a bundle containing a symlink: {path}")


class SkillBackupManager:
    """Snapshot, list, restore and prune skill bundle backups."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _manifest_path(self, snapshot_id: str) -> Path:
        return self.root / snapshot_id / MANIFEST_NAME

    def snapshot(self, skill_dirs: Iterable[Path], *, reason: str = "manual") -> str:
        """Copy the given skill directories and return the snapshot id."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        snapshot_id = f"{stamp}-{reason}"
        destination = self.root / snapshot_id
        (destination / "skills").mkdir(parents=True, exist_ok=False)
        entries: list[dict[str, str]] = []
        used_names: set[str] = set()
        for source in sorted(Path(item) for item in skill_dirs):
            if source.is_symlink() or not source.is_dir():
                raise ValueError(f"can only back up real skill directories: {source}")
            _reject_symlinks(source)
            name = source.name
            suffix = 1
            while name in used_names:
                suffix += 1
                name = f"{source.name}-{suffix}"
            used_names.add(name)
            target = destination / "skills" / name
            shutil.copytree(source, target)
            entries.append(
                {"id": source.name, "relative": name, "origin": str(source), "sha256": tree_sha256(target)}
            )
        manifest = {
            "id": snapshot_id,
            "reason": reason,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "skills": entries,
        }
        self._manifest_path(snapshot_id).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return snapshot_id

    def list(self) -> list[dict]:
        """Return snapshot manifests, newest first."""
        if not self.root.is_dir():
            return []
        snapshots: list[dict] = []
        for manifest_path in sorted(self.root.glob(f"*/{MANIFEST_NAME}"), reverse=True):
            try:
                snapshots.append(json.loads(manifest_path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Skipping unreadable backup manifest %s: %s", manifest_path, exc)
        return snapshots

    def get(self, snapshot_id: str) -> dict:
        path = self._manifest_path(snapshot_id)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise KeyError(f"unknown skill backup: {snapshot_id}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable skill backup manifest {path}: {exc}") from exc

    def restore(self, snapshot_id: str, *, skills_root: Path | str, overwrite: bool = False) -> list[str]:
        """Restore a snapshot into *skills_root* after verifying every digest."""
        manifest = self.get(snapshot_id)
        destination_root = Path(skills_root)
        destination_root.mkdir(parents=True, exist_ok=True)
        restored: list[str] = []
        for entry in manifest.get("skills", []):
            source = self.root / snapshot_id / "skills" / str(entry["relative"])
            if tree_sha256(source) != entry["sha256"]:
                raise ValueError(f"backup integrity check failed for skill {entry['id']!r}")
            target = destination_root / entry["id"]
            if target.exists() and not overwrite:
                raise FileExistsError(f"refusing to overwrite existing skill: {target}")
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target)
            restored.append(str(entry["id"]))
        return restored

    def prune(self, keep: int = 10) -> list[str]:
        """Delete all but the newest *keep* snapshots; returns removed ids."""
        if not self.root.is_dir():
            return []
        snapshots = sorted(path for path in self.root.iterdir() if path.is_dir())
        removed: list[str] = []
        for path in snapshots[: max(0, len(snapshots) - max(0, keep))]:
            shutil.rmtree(path)
            removed.append(path.name)
        return removed
