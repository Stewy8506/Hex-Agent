"""Signed registry manifest, artifact, extraction, and local scan gate tests."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cloud.registry_client import RegistryClient, RegistryError
from cloud.updater import canonical_json_bytes


class RegistryClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.private_key = Ed25519PrivateKey.generate()
        public = self.private_key.public_key().public_bytes_raw().hex()
        self.key_id = hashlib.sha256(bytes.fromhex(public)).hexdigest()[:16]
        self.client = RegistryClient("https://backend.example", access_token_provider=lambda: "token")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _envelope(self, payload: dict) -> dict:
        signature = self.private_key.sign(canonical_json_bytes(payload))
        return {
            "payload": payload,
            "signature": "ed25519:" + base64.urlsafe_b64encode(signature).rstrip(b"=").decode(),
            "key_id": self.key_id,
        }

    def _payload(self, data: bytes, **changes) -> dict:
        payload = {
            "package_id": "safe-skill",
            "kind": "skill",
            "version": "1.2.3",
            "publisher": "verified-publisher",
            "artifact_path": "registry/skills/safe-skill-1.2.3.tar.gz",
            "sha256": hashlib.sha256(data).hexdigest(),
            "permissions": ["R1:read_workspace", "R2:git_write"],
            "capabilities": ["git.diff"],
            "verify_hooks": [],
            "trust_badge": "verified_publisher",
            "skillspector_attestation": {
                "decision": "PASS", "risk_score": 0, "osv_cves": [], "rules_version": "1"
            },
        }
        payload.update(changes)
        return payload

    def _manifest(self, data: bytes, *, package_id: str = "safe-skill", **changes) -> dict:
        payload = self._payload(data, **changes)
        envelope = self._envelope(payload)
        document = {
            "algorithm": "ed25519", "public_key": self.private_key.public_key().public_bytes_raw().hex(),
            "key_id": self.key_id,
        }
        with patch.object(self.client._client, "_request_json", return_value=envelope), patch.object(
            self.client._client, "fetch_server_pubkey", return_value=document
        ):
            return self.client.install_manifest(package_id)

    @staticmethod
    def _archive(entries: list[tuple[str, bytes]], *, root: bool = False) -> bytes:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            if root:
                directory = tarfile.TarInfo(".")
                directory.type = tarfile.DIRTYPE
                archive.addfile(directory)
            for name, content in entries:
                info = tarfile.TarInfo(name)
                info.size = len(content)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(content))
        return output.getvalue()

    def test_signed_manifest_and_relative_artifact_are_verified(self) -> None:
        data = self._archive([("SKILL.md", b"# Safe skill\n")], root=True)
        payload = self._payload(data)
        envelope = self._envelope(payload)
        document = {
            "algorithm": "ed25519", "public_key": self.private_key.public_key().public_bytes_raw().hex(),
            "key_id": self.key_id,
        }
        with patch.object(self.client._client, "_request_json", return_value=envelope) as request, patch.object(
            self.client._client, "fetch_server_pubkey", return_value=document
        ):
            manifest = self.client.install_manifest("safe-skill", version="1.2.3")
        self.assertEqual(manifest["permissions"], ["R1:read_workspace", "R2:git_write"])
        self.assertEqual(request.call_args.args[0], "/v1/registry/packages/safe-skill/install-manifest")

        response = MagicMock()
        response.__enter__.return_value.read.return_value = data
        opener = MagicMock()
        opener.open.return_value = response
        with patch("cloud.registry_client.urllib.request.build_opener", return_value=opener):
            self.assertEqual(self.client.download_artifact(manifest), data)
        self.assertEqual(
            opener.open.call_args.args[0],
            "https://backend.example/v1/registry/artifacts/registry/skills/safe-skill-1.2.3.tar.gz",
        )

    def test_tampering_wrong_keys_and_malformed_attestations_fail_closed(self) -> None:
        data = self._archive([("tool.txt", b"safe")])
        payload = self._payload(data)
        envelope = self._envelope(payload)
        document = {
            "algorithm": "ed25519", "public_key": self.private_key.public_key().public_bytes_raw().hex(),
            "key_id": self.key_id,
        }
        envelope["payload"]["version"] = "9.9.9"
        with patch.object(self.client._client, "_request_json", return_value=envelope), patch.object(
            self.client._client, "fetch_server_pubkey", return_value=document
        ):
            with self.assertRaisesRegex(RegistryError, "signature"):
                self.client.install_manifest("safe-skill")

        other = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
        wrong_document = {
            "algorithm": "ed25519", "public_key": other,
            "key_id": hashlib.sha256(bytes.fromhex(other)).hexdigest()[:16],
        }
        with patch.object(self.client._client, "_request_json", return_value=self._envelope(payload)), patch.object(
            self.client._client, "fetch_server_pubkey", return_value=wrong_document
        ):
            with self.assertRaisesRegex(RegistryError, "signature"):
                self.client.install_manifest("safe-skill")

        for changes in (
            {"package_id": "other"},
            {"permissions": ["R5:shell_exec"]},
            {"trust_badge": "quarantined"},
            {"skillspector_attestation": {"decision": "REQUIRE_APPROVAL", "risk_score": 30, "osv_cves": []}},
            {"artifact_path": "../secret.tar.gz"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(RegistryError):
                    self._manifest(data, **changes)

    def test_artifact_digest_size_and_redirects_are_bounded(self) -> None:
        data = self._archive([("tool.txt", b"safe")])
        manifest = self._payload(data)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = data
        opener = MagicMock()
        opener.open.return_value = response
        with patch("cloud.registry_client.urllib.request.build_opener", return_value=opener):
            self.client.download_artifact(manifest)
            response.__enter__.return_value.read.return_value = b"tampered"
            with self.assertRaisesRegex(RegistryError, "digest"):
                self.client.download_artifact(manifest)
            response.__enter__.return_value.read.return_value = b"x" * (64 * 1024 * 1024 + 1)
            with self.assertRaisesRegex(RegistryError, "size"):
                self.client.download_artifact(manifest)

    def test_extraction_rejects_traversal_duplicates_links_specials_and_credentials(self) -> None:
        traversal = self._archive([("../escape", b"bad")])
        duplicate_output = io.BytesIO()
        with tarfile.open(fileobj=duplicate_output, mode="w:gz") as archive:
            for _ in range(2):
                info = tarfile.TarInfo("same.txt")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
        symlink_output = io.BytesIO()
        with tarfile.open(fileobj=symlink_output, mode="w:gz") as archive:
            info = tarfile.TarInfo("link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            archive.addfile(info)
        device_output = io.BytesIO()
        with tarfile.open(fileobj=device_output, mode="w:gz") as archive:
            info = tarfile.TarInfo("device")
            info.type = tarfile.CHRTYPE
            archive.addfile(info)
        archives = [
            traversal,
            duplicate_output.getvalue(),
            symlink_output.getvalue(),
            device_output.getvalue(),
            self._archive([(".env", b"SECRET=value")]),
            self._archive([("nested/credentials.json", b"{}")]),
            self._archive([("private.pem", b"key")]),
        ]
        for index, data in enumerate(archives):
            with self.subTest(index=index):
                destination = self.root / f"bad-{index}"
                destination.mkdir()
                with self.assertRaises(RegistryError):
                    self.client._extract(data, destination)
                if index == 1:
                    self.assertEqual((destination / "same.txt").read_bytes(), b"x")
                else:
                    self.assertEqual(list(destination.iterdir()), [])

        zip_output = io.BytesIO()
        with zipfile.ZipFile(zip_output, "w") as archive:
            info = zipfile.ZipInfo("linked")
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            archive.writestr(info, "/etc/passwd")
        destination = self.root / "zip-link"
        destination.mkdir()
        with self.assertRaises(RegistryError):
            self.client._extract(zip_output.getvalue(), destination)

    def test_extraction_allows_root_and_caps_resources(self) -> None:
        data = self._archive([("bin/tool", b"#!/bin/sh\n")], root=True)
        destination = self.root / "safe"
        destination.mkdir()
        self.client._extract(data, destination)
        if os.name == "posix":
            self.assertEqual((destination / "bin/tool").stat().st_mode & 0o777, 0o600)
        with patch("cloud.registry_client._MAX_EXPANDED_BYTES", 1):
            with self.assertRaisesRegex(RegistryError, "resource"):
                self.client._extract(data, self.root / "limited")

    def test_install_requires_allow_and_never_overwrites(self) -> None:
        safe_data = self._archive([("SKILL.md", b"# Safe skill\n")], root=True)
        destination = self.root / "installed"
        report = MagicMock()
        report.gate_decision = "ALLOW"
        report.to_dict.return_value = {"gate_decision": "ALLOW"}
        with patch.object(self.client, "install_manifest", return_value=self._payload(safe_data)), patch.object(
            self.client, "download_artifact", return_value=safe_data
        ), patch("harness_core.cognition.skillspector.SkillSpectorScanner.scan_bundle", return_value=report):
            result = self.client.install_package("safe-skill", destination)
        self.assertTrue((destination / "SKILL.md").is_file())
        self.assertEqual(result["local_scan"]["gate_decision"], "ALLOW")
        with self.assertRaisesRegex(RegistryError, "already exists"):
            self.client.install_package("safe-skill", destination)

        for decision in ("QUARANTINE", "REQUIRE_APPROVAL"):
            with self.subTest(decision=decision):
                blocked = self.root / decision
                report.gate_decision = decision
                with patch.object(self.client, "install_manifest", return_value=self._payload(safe_data)), patch.object(
                    self.client, "download_artifact", return_value=safe_data
                ), patch("harness_core.cognition.skillspector.SkillSpectorScanner.scan_bundle", return_value=report):
                    with self.assertRaisesRegex(RegistryError, decision):
                        self.client.install_package("safe-skill", blocked)
                self.assertFalse(blocked.exists())

class RegistryCliTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("harness_core.config_loader.load_hex_environment"), redirect_stdout(stdout), redirect_stderr(stderr):
            from harness_core.client.cli import main

            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_search_dispatch_forwards_filters(self) -> None:
        with patch("harness_core.client.commands.registry.RegistryClient") as client_type:
            client_type.return_value.search.return_value = [{
                "package_id": "safe-skill", "latest_version": "1.2.3",
                "trust_badge": "official", "display_name": "Safe Skill",
            }]
            code, stdout, stderr = self._run([
                "registry", "search", "safe", "--kind", "skill", "--tag", "git",
                "--min-trust", "official", "--include-deprecated", "--json",
            ])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)[0]["package_id"], "safe-skill")
        client_type.return_value.search.assert_called_once_with(
            "safe", kind="skill", tag="git", min_trust="official", include_deprecated=True
        )

    def test_install_dispatch_requires_destination_and_parses_components(self) -> None:
        with patch("harness_core.client.commands.registry.RegistryClient") as client_type:
            client_type.return_value.install_package.return_value = {
                "package_id": "safe-skill", "version": "1.2.3", "installed_path": "/tmp/safe-skill",
                "local_scan": {"gate_decision": "ALLOW"},
            }
            code, stdout, stderr = self._run([
                "registry", "install", "safe-skill", "--destination", "/tmp/safe-skill",
                "--version", "1.2.3", "--installed-component", "hex-core=0.22.0",
                "--installed-component", "hex-protocol=1.0.0",
            ])
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("Local SkillSpector gate: ALLOW", stdout)
        client_type.return_value.install_package.assert_called_once_with(
            "safe-skill", "/tmp/safe-skill", version="1.2.3",
            installed_components={"hex-core": "0.22.0", "hex-protocol": "1.0.0"},
        )


if __name__ == "__main__":
    unittest.main()
