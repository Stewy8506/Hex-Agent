"""Filesystem storage and atomic replacement for installed extensions."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any

from harness_core.extensions.manifest import ExtensionManifestError, load_manifest

_SENSITIVE_NAMES = {".env", "credentials.env", "credentials.json", "id_rsa", "id_ed25519"}


def default_root() -> Path:
    from harness_core.cognition.soul import get_hex_home

    return get_hex_home().resolve() / "extensions"


class ExtensionStore:
    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root).resolve() if root is not None else default_root()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def extension_path(self, extension_id: str) -> Path:
        path = self.root / extension_id
        if path.parent != self.root or extension_id in {".", ".."}:
            raise ExtensionManifestError("Invalid extension id.")
        return path

    def read(self, extension_id: str) -> tuple[dict[str, Any], Path]:
        root = self.extension_path(extension_id)
        return load_manifest(root), root

    def exists(self, extension_id: str) -> bool:
        return self.extension_path(extension_id).is_dir()

    def list_ids(self) -> list[str]:
        ids: list[str] = []
        for child in sorted(self.root.iterdir()):
            if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
                continue
            try:
                manifest = load_manifest(child)
            except ExtensionManifestError:
                continue
            if manifest["id"] == child.name:
                ids.append(child.name)
        return ids

    def stage(self, source: Path | str) -> tuple[Path, dict[str, Any]]:
        source = Path(source).expanduser().resolve()
        if not source.is_dir():
            raise ExtensionManifestError("Extension source must be a directory.")
        manifest = load_manifest(source)
        for current, dirs, files in os.walk(source, followlinks=False):
            current_path = Path(current)
            for name in list(dirs):
                candidate = current_path / name
                if candidate.is_symlink() or name in {".git", "__pycache__"}:
                    if candidate.is_symlink():
                        raise ExtensionManifestError("Extension source cannot contain symbolic links.")
                    dirs.remove(name)
            for name in files:
                candidate = current_path / name
                if candidate.is_symlink():
                    raise ExtensionManifestError("Extension source cannot contain symbolic links.")
                if name in _SENSITIVE_NAMES or name.endswith((".pem", ".key")):
                    raise ExtensionManifestError("Extension source cannot contain credential files.")
                if not stat.S_ISREG(candidate.stat().st_mode):
                    raise ExtensionManifestError("Extension source can contain only regular files and directories.")
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.root))
        try:
            shutil.copytree(
                source,
                staging,
                dirs_exist_ok=True,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
            )
            for current, dirs, files in os.walk(staging):
                for name in files:
                    path = Path(current) / name
                    path.chmod(path.stat().st_mode & 0o700 or 0o600)
            return staging, manifest
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def atomic_swap(self, extension_id: str, staging: Path) -> Path:
        target = self.extension_path(extension_id)
        backup: Path | None = None
        if target.exists():
            backup = self.root / f".backup-{uuid.uuid4().hex}"
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except Exception:
            if backup is not None and not target.exists():
                os.replace(backup, target)
            raise
        if backup is not None:
            shutil.rmtree(backup)
        return target

    def remove(self, extension_id: str) -> bool:
        target = self.extension_path(extension_id)
        if not target.exists():
            return False
        quarantine = self.root.parent / ".extensions-quarantine"
        quarantine.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(target, quarantine / f"{extension_id}-{uuid.uuid4().hex}")
        return True
