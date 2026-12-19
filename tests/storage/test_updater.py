"""Tests for the transactional updater: plan, apply, verify, rollback."""

from __future__ import annotations

import io
import json
import shutil
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from harness_core.updater import (
    DigestMismatchError,
    ManifestError,
    TransactionalUpdater,
    UpdateError,
    VerificationError,
)


def _artifact(source: Path, name: str, files: dict[str, str], kind: str = "tar.gz") -> Path:
    source.mkdir(parents=True, exist_ok=True)
    if kind == "zip":
        archive = source / f"{name}.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for relative, content in files.items():
                bundle.writestr(relative, content)
        return archive
    archive = source / f"{name}.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for relative, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(relative)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return archive


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestTransactionalUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.install = self.tmp / "install"
        self.install.mkdir()
        self.source = self.tmp / "source"
        self.state = self.tmp / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_manifest(self, components: list[dict]) -> None:
        self.source.mkdir(parents=True, exist_ok=True)
        (self.source / "manifest.json").write_text(
            json.dumps({"version": 1, "channel": "stable", "components": components}),
            encoding="utf-8",
        )

    def _component(self, name: str, version: str, files: dict[str, str], kind: str = "tar.gz", sha: str | None = None) -> dict:
        archive = _artifact(self.source, f"{name}-{version}", files, kind=kind)
        return {
            "name": name,
            "version": version,
            "artifact": archive.name,
            "sha256": sha or _sha(archive),
            "kind": kind,
        }

    def _updater(self, verifier=None) -> TransactionalUpdater:
        return TransactionalUpdater(self.install, self.source, self.state, verifier=verifier)

    # -- plan/apply -------------------------------------------------------

    def test_plan_and_apply_install(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        updater = self._updater()
        plan = updater.plan()
        self.assertEqual(len(plan), 1)
        self.assertIsNone(plan[0][1])

        report = updater.apply()
        self.assertEqual(report["status"], "applied")
        self.assertEqual((self.install / "bin" / "tool").read_text(encoding="utf-8"), "v1")
        self.assertEqual(updater.installed()["tool"].version, "1.0.0")
        self.assertEqual(updater.plan(), [])

    def test_second_apply_is_up_to_date(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        updater = self._updater()
        updater.apply()
        self.assertEqual(updater.apply()["status"], "up_to_date")

    def test_digest_mismatch_changes_nothing(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"}, sha="0" * 64)])
        with self.assertRaises(DigestMismatchError):
            self._updater().apply()
        self.assertEqual(list(self.install.iterdir()), [])
        self.assertFalse((self.state / "installed.json").exists())

    def test_dry_run_does_not_mutate(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        report = self._updater().apply(dry_run=True)
        self.assertTrue(report["dryRun"])
        self.assertEqual(list(self.install.iterdir()), [])
        self.assertFalse(self.state.exists())

    def test_traversal_member_rejected(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"../evil.txt": "pwned"})])
        with self.assertRaises(UpdateError):
            self._updater().apply()
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_zip_artifact_supported(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "zipped"}, kind="zip")])
        self._updater().apply()
        self.assertEqual((self.install / "bin" / "tool").read_text(encoding="utf-8"), "zipped")

    def test_removed_files_pruned_and_untracked_kept(self) -> None:
        (self.install / "user.txt").write_text("mine", encoding="utf-8")
        self._write_manifest([self._component("tool", "1.0.0", {"a.txt": "a1", "b.txt": "b1"})])
        updater = self._updater()
        updater.apply()
        self._write_manifest([self._component("tool", "2.0.0", {"a.txt": "a2"})])
        updater.apply()
        self.assertEqual((self.install / "a.txt").read_text(encoding="utf-8"), "a2")
        self.assertFalse((self.install / "b.txt").exists())
        self.assertEqual((self.install / "user.txt").read_text(encoding="utf-8"), "mine")

    # -- verify/rollback --------------------------------------------------

    def test_verify_failure_rolls_back(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        updater = self._updater()
        updater.apply()

        self._write_manifest([self._component("tool", "2.0.0", {"bin/tool": "v2"})])
        failing = self._updater(verifier=lambda root: False)
        applied = failing.apply()
        with self.assertRaises(VerificationError):
            failing.verify(applied["transactionId"])
        self.assertEqual((self.install / "bin" / "tool").read_text(encoding="utf-8"), "v1")
        self.assertEqual(failing.installed()["tool"].version, "1.0.0")

    def test_verify_success_and_manual_rollback(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        updater = self._updater()
        updater.apply()

        self._write_manifest([self._component("tool", "2.0.0", {"bin/tool": "v2"})])
        applied = updater.apply()
        self.assertEqual(updater.verify(applied["transactionId"])["status"], "verified")
        rolled = updater.rollback(applied["transactionId"])
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual((self.install / "bin" / "tool").read_text(encoding="utf-8"), "v1")
        self.assertEqual(updater.installed()["tool"].version, "1.0.0")

    def test_rollback_of_first_install_removes_files(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        updater = self._updater()
        applied = updater.apply()
        updater.rollback(applied["transactionId"])
        self.assertFalse((self.install / "bin" / "tool").exists())
        self.assertNotIn("tool", updater.installed())

    def test_status_reports_state_and_transactions(self) -> None:
        self._write_manifest([self._component("tool", "1.0.0", {"bin/tool": "v1"})])
        updater = self._updater()
        updater.apply()
        status = updater.status()
        self.assertEqual(status["installed"]["tool"]["version"], "1.0.0")
        self.assertEqual(status["transactions"][0]["status"], "applied")

    # -- manifest validation ---------------------------------------------

    def test_manifest_validation(self) -> None:
        bad = [
            {"version": 2},
            {"version": 1, "components": []},
            {"version": 1, "components": [{"name": "Tool", "version": "1", "artifact": "a.tgz", "sha256": "0" * 64}]},
            {"version": 1, "components": [{"name": "tool", "version": "1", "artifact": "../a.tgz", "sha256": "0" * 64}]},
            {"version": 1, "components": [{"name": "tool", "version": "1", "artifact": "a.tgz", "sha256": "xyz"}]},
            {"version": 1, "components": [{"name": "tool", "version": "1", "artifact": "a.tgz", "sha256": "0" * 64, "kind": "rar"}]},
        ]
        for payload in bad:
            self.source.mkdir(parents=True, exist_ok=True)
            (self.source / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ManifestError, msg=str(payload)):
                self._updater().load_manifest()

    def test_symlink_member_rejected(self) -> None:
        source = self.source
        source.mkdir(parents=True, exist_ok=True)
        archive = source / "evil.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            bundle.addfile(info)
        self._write_manifest(
            [{"name": "tool", "version": "1.0.0", "artifact": archive.name, "sha256": _sha(archive)}]
        )
        with self.assertRaises(UpdateError):
            self._updater().apply()

    def test_zip_member_with_backslash_rejected(self) -> None:
        self.source.mkdir(parents=True, exist_ok=True)
        archive = self.source / "evil.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("..\\evil.txt", "pwned")
        self._write_manifest(
            [{"name": "tool", "version": "1.0.0", "artifact": archive.name, "sha256": _sha(archive), "kind": "zip"}]
        )
        with self.assertRaises(UpdateError):
            self._updater().apply()

    def test_duplicate_component_names_rejected(self) -> None:
        component = self._component("tool", "1.0.0", {"bin/tool": "v1"})
        self._write_manifest([component, dict(component)])
        with self.assertRaises(ManifestError):
            self._updater().load_manifest()

    def test_missing_manifest(self) -> None:
        with self.assertRaises(ManifestError):
            self._updater().load_manifest()

    def test_unknown_transaction(self) -> None:
        with self.assertRaises(UpdateError):
            self._updater().rollback("txn_missing")
        with self.assertRaises(UpdateError):
            self._updater().verify("txn_missing")

    def test_status_skips_unreadable_journal(self) -> None:
        journal_dir = self.state / "transactions"
        journal_dir.mkdir(parents=True, exist_ok=True)
        (journal_dir / "bad.json").write_text("{not json", encoding="utf-8")
        status = self._updater().status()
        self.assertEqual(status["transactions"], [])
