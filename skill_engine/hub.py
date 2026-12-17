"""Skill hub: a pinned index, verified installs and publishing.

The index is agentskills.io-compatible in spirit: a JSON document listing skill
bundles with a source and a pinned digest. Installs are verified against the
digest, extracted through a traversal-safe tar reader and gated by
SkillSpector before they land in a skills root.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from harness_core.cognition.skillspector import SkillSpectorScanner

from .backups import tree_sha256

INDEX_VERSION = 1
MAX_INDEX_BYTES = 5_000_000
MAX_BUNDLE_BYTES = 50_000_000
FETCH_TIMEOUT_SECONDS = 15.0


class SkillHubError(RuntimeError):
    """Base error for hub index, install and publish operations."""


@dataclass(frozen=True)
class HubSkill:
    name: str
    description: str
    source: str
    sha256: str
    tags: tuple[str, ...] = ()


@dataclass
class SkillIndex:
    path: Path
    skills: dict[str, HubSkill] = field(default_factory=dict)

    def get(self, name: str) -> HubSkill:
        try:
            return self.skills[name]
        except KeyError as exc:
            raise SkillHubError(f"skill {name!r} is not in the hub index") from exc


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise SkillHubError(f"only HTTPS sources are allowed: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "HEX-SkillHub/1.0"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        data = response.read(MAX_BUNDLE_BYTES + 1)
    if len(data) > MAX_BUNDLE_BYTES:
        raise SkillHubError(f"bundle exceeds {MAX_BUNDLE_BYTES} bytes: {url}")
    return data


def _read_source(source: str) -> bytes:
    if source.startswith(("http://", "https://")):
        return _fetch(source)
    path = Path(source)
    if not path.is_file():
        raise SkillHubError(f"source is not a file: {source}")
    if path.stat().st_size > MAX_BUNDLE_BYTES:
        raise SkillHubError(f"bundle exceeds {MAX_BUNDLE_BYTES} bytes: {source}")
    return path.read_bytes()


def _source_digest(source: str) -> str:
    path = Path(source)
    if path.is_dir():
        return tree_sha256(path)
    return _sha256_bytes(_read_source(source))


def _safe_extract(data: bytes, destination: Path) -> None:
    """Extract a .tar.gz only if every member is a plain relative file/dir."""
    total = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts:
                raise SkillHubError(f"archive member escapes the destination: {member.name}")
            if member.issym() or member.islnk() or member.isdev():
                raise SkillHubError(f"archive member is a link or device: {member.name}")
            total += max(0, member.size)
        if total > MAX_BUNDLE_BYTES:
            raise SkillHubError("archive expands beyond the bundle size limit")
        archive.extractall(destination, members=[m for m in members if m.isreg() or m.isdir()])


def _find_bundle_root(directory: Path) -> Path:
    """A bundle is a directory containing SKILL.md (possibly one level down)."""
    if (directory / "SKILL.md").is_file():
        return directory
    candidates = sorted(directory.glob("*/SKILL.md"))
    if len(candidates) == 1:
        return candidates[0].parent
    raise SkillHubError(f"archive does not contain exactly one SKILL.md bundle: {directory}")


class SkillHub:
    """Load an index, install verified bundles and publish local skills."""

    def __init__(self, scanner: SkillSpectorScanner | None = None) -> None:
        self._scanner = scanner

    # -- index -------------------------------------------------------------

    def load_index(self, location: str | Path) -> SkillIndex:
        """Load an index from a local path or an HTTPS URL."""
        if isinstance(location, str) and location.startswith(("http://", "https://")):
            data = _fetch(location)
            path = Path(".") / "remote-index.json"
        else:
            path = Path(location)
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise SkillHubError(f"cannot read index {path}: {exc}") from exc
        if len(data) > MAX_INDEX_BYTES:
            raise SkillHubError("hub index is too large")
        try:
            raw = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SkillHubError(f"invalid hub index: {exc}") from exc
        return self._parse_index(raw, path)

    def _parse_index(self, raw: Any, path: Path) -> SkillIndex:
        if not isinstance(raw, dict) or raw.get("version") != INDEX_VERSION:
            raise SkillHubError(f"hub index version must be {INDEX_VERSION}")
        entries = raw.get("skills")
        if not isinstance(entries, list):
            raise SkillHubError("hub index 'skills' must be a list")
        index = SkillIndex(path=path)
        for item in entries:
            if not isinstance(item, dict):
                raise SkillHubError("hub index entries must be objects")
            name = str(item.get("name", "")).strip()
            source = str(item.get("source", "")).strip()
            digest = str(item.get("sha256", "")).strip()
            if not name or name in index.skills:
                raise SkillHubError(f"hub index names must be unique and non-empty: {name!r}")
            if not source or len(digest) != 64:
                raise SkillHubError(f"hub index entry {name!r} needs a source and a sha256")
            tags = item.get("tags", [])
            if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
                raise SkillHubError(f"hub index entry {name!r} tags must be strings")
            index.skills[name] = HubSkill(
                name=name,
                description=str(item.get("description", ""))[:500],
                source=source,
                sha256=digest,
                tags=tuple(tags),
            )
        return index

    def save_index(self, index: SkillIndex) -> None:
        payload = {
            "version": INDEX_VERSION,
            "skills": [
                {
                    "name": skill.name,
                    "description": skill.description,
                    "source": skill.source,
                    "sha256": skill.sha256,
                    "tags": list(skill.tags),
                }
                for skill in sorted(index.skills.values(), key=lambda entry: entry.name)
            ],
        }
        index.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = index.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, index.path)

    # -- install -----------------------------------------------------------

    def _scanner_or_default(self) -> SkillSpectorScanner:
        if self._scanner is None:
            self._scanner = SkillSpectorScanner(None)
        return self._scanner

    def _gate(self, bundle: Path) -> None:
        report = self._scanner_or_default().scan_bundle(bundle)
        if report.gate_decision != "ALLOW":
            raise SkillHubError(
                f"skill {bundle.name!r} failed the SkillSpector gate: {report.gate_decision} "
                f"(score {report.risk_score})"
            )

    def install(self, name: str, index: SkillIndex, dest_root: Path | str) -> Path:
        """Install a skill from the index into *dest_root*, verified and gated."""
        entry = index.get(name)
        destination_root = Path(dest_root)
        destination_root.mkdir(parents=True, exist_ok=True)
        destination = destination_root / name
        if destination.exists():
            raise SkillHubError(f"skill already installed: {destination}")

        staging = Path(tempfile.mkdtemp(prefix=f".install-{name}-", dir=str(destination_root)))
        try:
            source_path = Path(entry.source)
            if source_path.is_dir():
                if tree_sha256(source_path) != entry.sha256:
                    raise SkillHubError(f"digest mismatch for {name!r}")
                shutil.copytree(source_path, staging / "bundle")
            else:
                data = _read_source(entry.source)
                if _sha256_bytes(data) != entry.sha256:
                    raise SkillHubError(f"digest mismatch for {name!r}")
                _safe_extract(data, staging / "extracted")
            bundle = _find_bundle_root(staging / "bundle" if source_path.is_dir() else staging / "extracted")
            self._gate(bundle)
            os.replace(bundle, destination)
            return destination
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    # -- publish -----------------------------------------------------------

    def publish(
        self,
        skill_dir: Path | str,
        index_path: Path | str,
        *,
        description: str = "",
        tags: tuple[str, ...] = (),
    ) -> HubSkill:
        """Archive a local skill next to the index and add/update its entry."""
        source = Path(skill_dir)
        if not (source / "SKILL.md").is_file():
            raise SkillHubError(f"not a skill bundle (missing SKILL.md): {source}")
        index_file = Path(index_path)
        index = (
            self.load_index(index_file)
            if index_file.is_file()
            else SkillIndex(path=index_file)
        )
        archive_dir = index_file.parent / "archives"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_path = archive_dir / f"{source.name}.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(source, arcname=source.name)
        data = archive_path.read_bytes()
        entry = HubSkill(
            name=source.name,
            description=description,
            source=str(archive_path),
            sha256=_sha256_bytes(data),
            tags=tuple(tags),
        )
        index.skills[entry.name] = entry
        self.save_index(index)
        return entry
