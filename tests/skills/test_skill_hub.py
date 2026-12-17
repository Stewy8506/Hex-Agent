"""Tests for the skill hub: index, verified install and publish."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_core.skills.backups import tree_sha256
from harness_core.skills.hub import SkillHub, SkillHubError


class _Scanner:
    """Deterministic stand-in for SkillSpector."""

    def __init__(self, decision: str = "ALLOW") -> None:
        self.decision = decision

    def scan_bundle(self, bundle: Path) -> SimpleNamespace:
        return SimpleNamespace(gate_decision=self.decision, risk_score=0)


def _skill(root: Path, name: str = "alpha") -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(f"---\nname: {name}\n---\n\nBody.\n", encoding="utf-8")
    return directory


def _targz(tmp_path: Path, members: dict[str, bytes], name: str = "bundle.tar.gz") -> Path:
    path = tmp_path / name
    with tarfile.open(path, "w:gz") as archive:
        for member_name, content in members.items():
            info = tarfile.TarInfo(member_name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return path


def _index_file(tmp_path: Path, entries: list[dict]) -> Path:
    path = tmp_path / "index.json"
    path.write_text(json.dumps({"version": 1, "skills": entries}), encoding="utf-8")
    return path


def _entry(name: str, source: Path, digest: str) -> dict:
    return {"name": name, "description": "test", "source": str(source), "sha256": digest}


def test_publish_then_install_round_trip(tmp_path: Path) -> None:
    hub = SkillHub(scanner=_Scanner())
    index_path = tmp_path / "hub" / "index.json"
    skill = _skill(tmp_path, "alpha")
    published = hub.publish(skill, index_path, description="Alpha skill", tags=("demo",))
    assert published.name == "alpha"
    index = hub.load_index(index_path)
    destination = hub.install("alpha", index, tmp_path / "installed")
    assert (destination / "SKILL.md").is_file()
    assert destination.name == "alpha"


def test_install_rejects_digest_mismatch(tmp_path: Path) -> None:
    archive = _targz(tmp_path, {"alpha/SKILL.md": b"---\nname: alpha\n---\n"})
    index_path = _index_file(tmp_path, [_entry("alpha", archive, "0" * 64)])
    hub = SkillHub(scanner=_Scanner())
    with pytest.raises(SkillHubError, match="digest mismatch"):
        hub.install("alpha", hub.load_index(index_path), tmp_path / "installed")


def test_install_rejects_quarantined_bundle(tmp_path: Path) -> None:
    archive = _targz(tmp_path, {"alpha/SKILL.md": b"---\nname: alpha\n---\n"})
    import hashlib

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    index = SkillHub(scanner=_Scanner("QUARANTINE")).load_index(_index_file(tmp_path, [_entry("alpha", archive, digest)]))
    with pytest.raises(SkillHubError, match="SkillSpector gate"):
        SkillHub(scanner=_Scanner("QUARANTINE")).install("alpha", index, tmp_path / "installed")
    assert not (tmp_path / "installed" / "alpha").exists()


def test_install_rejects_traversal_member(tmp_path: Path) -> None:
    import hashlib

    archive = _targz(tmp_path, {"../evil.txt": b"pwned"})
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    hub = SkillHub(scanner=_Scanner())
    index = hub.load_index(_index_file(tmp_path, [_entry("evil", archive, digest)]))
    with pytest.raises(SkillHubError, match="escapes the destination"):
        hub.install("evil", index, tmp_path / "installed")


def test_install_rejects_symlink_member(tmp_path: Path) -> None:
    import hashlib

    archive = tmp_path / "link.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("alpha/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    hub = SkillHub(scanner=_Scanner())
    index = hub.load_index(_index_file(tmp_path, [_entry("alpha", archive, digest)]))
    with pytest.raises(SkillHubError, match="link or device"):
        hub.install("alpha", index, tmp_path / "installed")


def test_install_refuses_overwrite(tmp_path: Path) -> None:
    hub = SkillHub(scanner=_Scanner())
    index_path = tmp_path / "hub" / "index.json"
    hub.publish(_skill(tmp_path, "alpha"), index_path)
    index = hub.load_index(index_path)
    hub.install("alpha", index, tmp_path / "installed")
    with pytest.raises(SkillHubError, match="already installed"):
        hub.install("alpha", index, tmp_path / "installed")


def test_install_from_local_directory_source(tmp_path: Path) -> None:
    source = _skill(tmp_path, "local-skill")
    index = SkillHub(scanner=_Scanner()).load_index(
        _index_file(tmp_path, [_entry("local-skill", source, tree_sha256(source))])
    )
    destination = SkillHub(scanner=_Scanner()).install("local-skill", index, tmp_path / "installed")
    assert (destination / "SKILL.md").is_file()


def test_index_rejects_duplicate_names_and_bad_version(tmp_path: Path) -> None:
    entry = _entry("alpha", tmp_path / "x", "0" * 64)
    path = _index_file(tmp_path, [entry, entry])
    with pytest.raises(SkillHubError, match="unique"):
        SkillHub().load_index(path)
    path.write_text(json.dumps({"version": 99, "skills": []}), encoding="utf-8")
    with pytest.raises(SkillHubError, match="version"):
        SkillHub().load_index(path)
