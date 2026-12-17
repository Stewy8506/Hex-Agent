"""Transactional update engine with snapshots, a journal and rollback.

The engine installs *file-bundle* artifacts (``tar.gz``/``zip``) from a local
source directory described by ``manifest.json``. Every apply pre-verifies all
artifact digests before the first write, snapshots the files it is about to
replace, journals the transaction, and can verify or roll it back afterwards.

It deliberately does not install Python wheels: pip owns the Python package.
This engine is for vendored trees and native binaries (the things install.sh
places under ``~/.hex``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
STATE_NAME = "installed.json"
MANIFEST_VERSION = 1
SUPPORTED_KINDS = frozenset({"tar.gz", "zip"})

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class UpdateError(RuntimeError):
    """Base error for update operations."""


class ManifestError(UpdateError, ValueError):
    """The update manifest is malformed."""


class DigestMismatchError(UpdateError):
    """An artifact does not match its pinned digest."""


class VerificationError(UpdateError):
    """A transaction failed post-apply verification."""


@dataclass(frozen=True)
class ComponentArtifact:
    """One installable component in a manifest."""

    name: str
    version: str
    artifact: str
    sha256: str
    kind: str = "tar.gz"

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "version": self.version,
            "artifact": self.artifact,
            "sha256": self.sha256,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class UpdateManifest:
    """A validated update manifest."""

    version: int
    channel: str
    components: tuple[ComponentArtifact, ...]

    @classmethod
    def from_dict(cls, data: Any) -> UpdateManifest:
        if not isinstance(data, dict):
            raise ManifestError("manifest must be an object")
        if data.get("version") != MANIFEST_VERSION:
            raise ManifestError(f"manifest.version must be {MANIFEST_VERSION}")
        channel = data.get("channel", "stable")
        if not isinstance(channel, str) or not channel.strip():
            raise ManifestError("manifest.channel must be a non-empty string")
        raw_components = data.get("components")
        if not isinstance(raw_components, list) or not raw_components:
            raise ManifestError("manifest.components must be a non-empty list")
        seen: set[str] = set()
        components: list[ComponentArtifact] = []
        for index, raw in enumerate(raw_components):
            if not isinstance(raw, dict):
                raise ManifestError(f"components[{index}] must be an object")
            extra = set(raw) - {"name", "version", "artifact", "sha256", "kind"}
            if extra:
                raise ManifestError(f"components[{index}] has unsupported fields: {', '.join(sorted(extra))}")
            name = raw.get("name")
            if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or name in seen:
                raise ManifestError(f"components[{index}].name must be a unique lowercase identifier")
            seen.add(name)
            version = raw.get("version")
            if not isinstance(version, str) or not version.strip():
                raise ManifestError(f"components[{index}].version is required")
            artifact = raw.get("artifact")
            if not isinstance(artifact, str) or not artifact.strip():
                raise ManifestError(f"components[{index}].artifact is required")
            artifact_path = PurePosixPath(artifact)
            if artifact_path.is_absolute() or ".." in artifact_path.parts or "\\" in artifact:
                raise ManifestError(f"components[{index}].artifact must be a relative path inside the source")
            sha256 = raw.get("sha256")
            if not isinstance(sha256, str) or not _SHA_RE.fullmatch(sha256):
                raise ManifestError(f"components[{index}].sha256 must be a lowercase 64-hex digest")
            kind = raw.get("kind", "tar.gz")
            if kind not in SUPPORTED_KINDS:
                raise ManifestError(f"components[{index}].kind must be one of {', '.join(sorted(SUPPORTED_KINDS))}")
            components.append(ComponentArtifact(name, version.strip(), artifact, sha256, kind))
        return cls(version=MANIFEST_VERSION, channel=channel.strip(), components=tuple(components))


@dataclass(frozen=True)
class InstalledComponent:
    """Recorded state of one installed component."""

    version: str
    sha256: str
    files: tuple[str, ...]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_member_name(name: str) -> PurePosixPath:
    if "\\" in name:
        raise UpdateError(f"archive member uses a backslash path: {name!r}")
    member = PurePosixPath(name)
    if member.is_absolute() or ".." in member.parts:
        raise UpdateError(f"archive member escapes the destination: {name!r}")
    return member


def _safe_extract_archive(archive: Path, kind: str, destination: Path) -> None:
    """Extract a tar.gz/zip after validating every member."""
    destination.mkdir(parents=True, exist_ok=True)
    if kind == "zip":
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                _safe_member_name(info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise UpdateError(f"archive member is a symlink: {info.filename!r}")
            bundle.extractall(destination)
    else:
        with tarfile.open(archive, "r:gz") as bundle:
            members = bundle.getmembers()
            for member in members:
                _safe_member_name(member.name)
                if member.issym() or member.islnk() or member.isdev():
                    raise UpdateError(f"archive member is a link or device: {member.name!r}")
            bundle.extractall(destination, members=[m for m in members if m.isreg() or m.isdir()])
    for path in destination.rglob("*"):
        if path.is_symlink():
            raise UpdateError(f"archive extracted a symlink: {path}")


def _collect_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            files[path.relative_to(root).as_posix()] = path
    return files


class TransactionalUpdater:
    """Plan, apply, verify and roll back file-bundle component updates."""

    def __init__(
        self,
        install_root: Path | str,
        source_dir: Path | str,
        state_dir: Path | str,
        verifier: Callable[[Path], bool] | None = None,
    ) -> None:
        self.install_root = Path(install_root).resolve()
        self.source_dir = Path(source_dir).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.state_path = self.state_dir / STATE_NAME
        self.transactions_dir = self.state_dir / "transactions"
        self.rollbacks_dir = self.state_dir / "rollbacks"
        self.verifier = verifier or self._default_verifier

    # -- state and journal -------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"components": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise UpdateError(f"unreadable install state {self.state_path}: {exc}") from exc
        components = data.get("components") if isinstance(data, dict) else None
        return {"components": components if isinstance(components, dict) else {}}

    def _write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, path)

    def _save_state(self, state: dict[str, Any]) -> None:
        self._write_json(self.state_path, state)

    def installed(self) -> dict[str, InstalledComponent]:
        result: dict[str, InstalledComponent] = {}
        for name, raw in self._load_state()["components"].items():
            if not isinstance(raw, dict):
                continue
            result[name] = InstalledComponent(
                version=str(raw.get("version", "")),
                sha256=str(raw.get("sha256", "")),
                files=tuple(str(item) for item in raw.get("files", [])),
            )
        return result

    def _journal_path(self, transaction_id: str) -> Path:
        return self.transactions_dir / f"{transaction_id}.json"

    def _write_journal(self, journal: dict[str, Any]) -> None:
        self._write_json(self._journal_path(journal["transactionId"]), journal)

    def _read_journal(self, transaction_id: str) -> dict[str, Any]:
        path = self._journal_path(transaction_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise UpdateError(f"unknown transaction: {transaction_id}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise UpdateError(f"unreadable transaction journal {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise UpdateError(f"invalid transaction journal: {path}")
        return data

    # -- manifest and plan -------------------------------------------------

    def load_manifest(self) -> UpdateManifest:
        path = self.source_dir / MANIFEST_NAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ManifestError(f"missing update manifest: {path}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ManifestError(f"cannot read update manifest {path}: {exc}") from exc
        return UpdateManifest.from_dict(raw)

    def plan(self) -> list[tuple[ComponentArtifact, InstalledComponent | None]]:
        installed = self.installed()
        planned: list[tuple[ComponentArtifact, InstalledComponent | None]] = []
        for component in self.load_manifest().components:
            current = installed.get(component.name)
            if current is None or current.version != component.version or current.sha256 != component.sha256:
                planned.append((component, current))
        return planned

    # -- apply / verify / rollback -----------------------------------------

    def _preverify(self, planned: list[tuple[ComponentArtifact, InstalledComponent | None]]) -> list[tuple[ComponentArtifact, Path]]:
        verified: list[tuple[ComponentArtifact, Path]] = []
        for component, _current in planned:
            artifact_path = (self.source_dir / component.artifact).resolve()
            if not artifact_path.is_file() or not artifact_path.is_relative_to(self.source_dir):
                raise UpdateError(f"artifact missing or outside the source: {component.artifact}")
            digest = _sha256_file(artifact_path)
            if digest != component.sha256:
                raise DigestMismatchError(
                    f"{component.name}: expected {component.sha256[:12]}, got {digest[:12]}"
                )
            verified.append((component, artifact_path))
        return verified

    def _snapshot(self, installed: InstalledComponent, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=False)
        copied: list[str] = []
        for relative in installed.files:
            source = self.install_root / relative
            if source.is_file():
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                copied.append(relative)
        (destination / "snapshot.json").write_text(json.dumps({"files": copied}), encoding="utf-8")

    def _apply_component(
        self,
        component: ComponentArtifact,
        artifact_path: Path,
        state: dict[str, Any],
    ) -> None:
        current = state["components"].get(component.name)
        if isinstance(current, dict):
            snapshot_dir = self._pending_snapshot_dir / component.name
            self._snapshot(
                InstalledComponent(
                    version=str(current.get("version", "")),
                    sha256=str(current.get("sha256", "")),
                    files=tuple(str(item) for item in current.get("files", [])),
                ),
                snapshot_dir,
            )
        staging = Path(tempfile.mkdtemp(prefix=f".update-{component.name}-", dir=str(self.state_dir)))
        try:
            _safe_extract_archive(artifact_path, component.kind, staging)
            files = _collect_files(staging)
            if not files:
                raise UpdateError(f"artifact for {component.name} contains no files")
            for relative, source in files.items():
                target = self.install_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(target.name + ".hex-new")
                shutil.copy2(source, temporary)
                os.replace(temporary, target)
            previous_files = set(current.get("files", [])) if isinstance(current, dict) else set()
            for stale in sorted(previous_files - set(files)):
                stale_path = self.install_root / stale
                if stale_path.is_file() and not stale_path.is_symlink():
                    stale_path.unlink()
            state["components"][component.name] = {
                "version": component.version,
                "sha256": component.sha256,
                "files": sorted(files),
            }
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def apply(
        self,
        plan: list[tuple[ComponentArtifact, InstalledComponent | None]] | None = None,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Apply a plan. Artifacts are pre-verified before the first write."""
        planned = list(self.plan() if plan is None else plan)
        if dry_run:
            return {
                "dryRun": True,
                "transactionId": None,
                "components": [
                    {"name": component.name, "from": current.version if current else None, "to": component.version}
                    for component, current in planned
                ],
            }
        if not planned:
            return {"dryRun": False, "transactionId": None, "components": [], "status": "up_to_date"}
        transaction_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
        verified = self._preverify(planned)
        state = self._load_state()
        journal: dict[str, Any] = {
            "transactionId": transaction_id,
            "startedAt": _now_iso(),
            "status": "applying",
            "components": {
                component.name: {
                    "from": current.version if current else None,
                    "to": component.version,
                    "previous": state["components"].get(component.name),
                }
                for component, current in planned
            },
        }
        self._write_journal(journal)
        self._pending_snapshot_dir = self.rollbacks_dir / transaction_id
        try:
            for component, artifact_path in verified:
                self._apply_component(component, artifact_path, state)
            self._save_state(state)
        except Exception as exc:
            logger.error("Update transaction %s failed; rolling back: %s", transaction_id, exc)
            journal["status"] = "failed"
            self._write_journal(journal)
            self.rollback(transaction_id)
            raise
        journal["status"] = "applied"
        journal["appliedAt"] = _now_iso()
        self._write_journal(journal)
        return {
            "dryRun": False,
            "transactionId": transaction_id,
            "status": "applied",
            "components": [{"name": component.name, "to": component.version} for component, _ in planned],
        }

    def _default_verifier(self, root: Path) -> bool:
        return all(
            (root / relative).is_file()
            for component in self.installed().values()
            for relative in component.files
        )

    def verify(self, transaction_id: str) -> dict[str, Any]:
        """Run the verifier; roll back and raise when it fails."""
        journal = self._read_journal(transaction_id)
        if not self.verifier(self.install_root):
            journal["status"] = "verification_failed"
            self._write_journal(journal)
            self.rollback(transaction_id)
            raise VerificationError(f"verification failed for {transaction_id}; rolled back")
        journal["status"] = "verified"
        journal["verifiedAt"] = _now_iso()
        self._write_journal(journal)
        return {"transactionId": transaction_id, "status": "verified"}

    def rollback(self, transaction_id: str) -> dict[str, Any]:
        """Restore the snapshot of a transaction and its previous state."""
        journal = self._read_journal(transaction_id)
        state = self._load_state()
        restored: list[str] = []
        for name, info in (journal.get("components") or {}).items():
            snapshot = self.rollbacks_dir / transaction_id / name
            if snapshot.is_dir():
                meta = json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8"))
                for relative in meta.get("files", []):
                    source = snapshot / relative
                    target = self.install_root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                previous = info.get("previous")
                if previous is None:
                    state["components"].pop(name, None)
                else:
                    state["components"][name] = previous
                restored.append(name)
            else:
                current = state["components"].pop(name, None)
                if isinstance(current, dict):
                    for relative in current.get("files", []):
                        path = self.install_root / relative
                        if path.is_file() and not path.is_symlink():
                            path.unlink()
                restored.append(name)
        self._save_state(state)
        journal["status"] = "rolled_back"
        journal["rolledBackAt"] = _now_iso()
        self._write_journal(journal)
        return {"transactionId": transaction_id, "status": "rolled_back", "components": restored}

    def status(self) -> dict[str, Any]:
        """Installed components plus the newest transactions."""
        transactions: list[dict[str, Any]] = []
        if self.transactions_dir.is_dir():
            for path in sorted(self.transactions_dir.glob("*.json"), reverse=True)[:10]:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning("Skipping unreadable transaction journal %s: %s", path, exc)
                    continue
                transactions.append(
                    {
                        "transactionId": data.get("transactionId"),
                        "status": data.get("status"),
                        "startedAt": data.get("startedAt"),
                        "components": sorted((data.get("components") or {}).keys()),
                    }
                )
        return {
            "installRoot": str(self.install_root),
            "source": str(self.source_dir),
            "installed": {
                name: {"version": item.version, "sha256": item.sha256, "files": len(item.files)}
                for name, item in sorted(self.installed().items())
            },
            "transactions": transactions,
        }
