"""Tests for Antigravity credential persistence and token propagation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.providers.antigravity_provider import (
    AntigravityCredential,
    AntigravityOAuthManager,
    ProviderUnavailableError,
)


def _manager(tmp: Path, **kwargs) -> AntigravityOAuthManager:
    return AntigravityOAuthManager(
        auth_file=kwargs.pop("auth_file", tmp / "hexcfg" / "antigravity_auth.json"),
        ide_db_paths=[],
        external_auth_paths=[],
        allow_keychain=False,
        **kwargs,
    )


class TestCredentialPersistence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_save_and_load_round_trip_with_private_permissions(self) -> None:
        manager = _manager(self.tmp)
        credential = AntigravityCredential(access_token="a", refresh_token="r", project_id="p1")
        path = manager.save_credential(credential)
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        loaded = manager._from_hex_auth_file()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.access_token, "a")
        self.assertEqual(loaded.refresh_token, "r")

    def test_sync_updates_only_the_hex_config_dir(self) -> None:
        config_dir = self.tmp / "hexcfg"
        config_dir.mkdir()
        credentials_env = config_dir / "credentials.env"
        credentials_env.write_text("HEX_ANTIGRAVITY_TOKEN=old\n", encoding="utf-8")

        cwd = self.tmp / "cwd"
        (cwd / ".hex").mkdir(parents=True)
        cwd_env = cwd / ".hex" / "credentials.env"
        cwd_env.write_text("HEX_ANTIGRAVITY_TOKEN=must-not-change\n", encoding="utf-8")

        manager = _manager(self.tmp, auth_file=config_dir / "auth.json")
        previous = os.getcwd()
        os.chdir(cwd)
        try:
            with patch.dict(os.environ, {"HEX_CONFIG_DIR": str(config_dir)}), patch.object(
                AntigravityOAuthManager, "_is_test_env", staticmethod(lambda: False)
            ):
                manager._sync_to_credentials_env(
                    AntigravityCredential(access_token="fresh-token", refresh_token="r")
                )
        finally:
            os.chdir(previous)

        self.assertIn("HEX_ANTIGRAVITY_TOKEN=fresh-token", credentials_env.read_text(encoding="utf-8"))
        # The working directory copy is never written to.
        self.assertIn("must-not-change", cwd_env.read_text(encoding="utf-8"))

    def test_refresh_success(self) -> None:
        def transport(url: str, headers: dict, body: bytes | None, method: str) -> tuple[int, bytes]:
            return 200, json.dumps({"access_token": "new", "expires_in": 3600}).encode()

        manager = _manager(self.tmp, http_transport=transport)
        refreshed = manager.refresh_access_token(AntigravityCredential(access_token="old", refresh_token="r"))
        self.assertEqual(refreshed.access_token, "new")
        self.assertEqual(refreshed.refresh_token, "r")

    def test_refresh_failure_raises(self) -> None:
        def denied(url: str, headers: dict, body: bytes | None, method: str) -> tuple[int, bytes]:
            return 401, b"denied"

        with self.assertRaises(ProviderUnavailableError):
            _manager(self.tmp, http_transport=denied).refresh_access_token(
                AntigravityCredential(access_token="old", refresh_token="r")
            )

    def test_refresh_without_refresh_token_raises(self) -> None:
        with self.assertRaises(ProviderUnavailableError):
            _manager(self.tmp).refresh_access_token(AntigravityCredential(access_token="old"))

    def test_resolve_credential_with_nothing_configured(self) -> None:
        self.assertIsNone(_manager(self.tmp).resolve_credential(auto_refresh=False))

    def test_corrupt_auth_file_is_ignored(self) -> None:
        auth_file = self.tmp / "hexcfg" / "antigravity_auth.json"
        auth_file.parent.mkdir(parents=True)
        auth_file.write_text("{not json", encoding="utf-8")
        self.assertIsNone(_manager(self.tmp)._from_hex_auth_file())


class TestExternalAuthDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _manager_with(self, path: Path) -> AntigravityOAuthManager:
        return AntigravityOAuthManager(
            auth_file=self.tmp / "hexcfg" / "auth.json",
            ide_db_paths=[],
            external_auth_paths=[path],
            allow_keychain=False,
        )

    def test_picoclaw_format(self) -> None:
        path = self.tmp / "picoclaw.json"
        path.write_text(json.dumps({"credentials": {"google-antigravity": {"access_token": "a", "refresh_token": "r"}}}), encoding="utf-8")
        credential = self._manager_with(path)._from_external_auth_files()
        self.assertIsNotNone(credential)
        self.assertEqual(credential.access_token, "a")
        self.assertTrue(credential.source.startswith("picoclaw:"))

    def test_opencode_accounts_skips_disabled(self) -> None:
        path = self.tmp / "accounts.json"
        path.write_text(json.dumps({"accounts": [{"disabled": True, "access": "nope"}, {"access": "yes-token", "refresh": "r"}]}), encoding="utf-8")
        credential = self._manager_with(path)._from_external_auth_files()
        self.assertIsNotNone(credential)
        self.assertEqual(credential.access_token, "yes-token")
        self.assertTrue(credential.source.startswith("opencode:"))

    def test_direct_adc_format(self) -> None:
        path = self.tmp / "adc.json"
        path.write_text(json.dumps({"access_token": "direct", "refresh_token": "rd", "project_id": "p"}), encoding="utf-8")
        credential = self._manager_with(path)._from_external_auth_files()
        self.assertEqual(credential.access_token, "direct")
        self.assertTrue(credential.source.startswith("external:"))

    def test_invalid_or_empty_files_are_skipped(self) -> None:
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        empty = self.tmp / "empty.json"
        empty.write_text(json.dumps({"accounts": [{"disabled": True}]}), encoding="utf-8")
        self.assertIsNone(self._manager_with(bad)._from_external_auth_files())
        self.assertIsNone(self._manager_with(empty)._from_external_auth_files())
        self.assertIsNone(self._manager_with(self.tmp / "missing.json")._from_external_auth_files())

    def test_keychain_probe_is_macos_only(self) -> None:
        with patch("harness_core.providers.antigravity_provider.platform.system", return_value="Linux"):
            self.assertIsNone(_manager(self.tmp)._from_os_keychain())

    def test_resolve_credential_prefers_the_hex_auth_file(self) -> None:
        manager = _manager(self.tmp)
        manager.save_credential(AntigravityCredential(access_token="file-token", refresh_token="r"))
        resolved = manager.resolve_credential(auto_refresh=False)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.access_token, "file-token")
