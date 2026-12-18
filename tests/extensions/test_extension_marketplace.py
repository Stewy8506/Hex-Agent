from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.extensions.lifecycle import ExtensionManager
from harness_core.extensions.marketplace import (
    MarketplaceError,
    RegistryClient,
    SourceCatalog,
    _clone_git,
    _run_git,
    atomic_write_json,
    materialize_git,
    registry_entry_to_manifest,
    validate_public_https_url,
    validate_source_descriptor,
)


class FakeTransport:
    def send_request(self, method, params=None, timeout=30.0):
        if method == "initialize":
            return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "test", "version": "1"}}
        if method == "tools/list":
            return {"tools": []}
        raise ValueError(method)

    def send_notification(self, method, params=None):
        pass

    def close(self):
        pass


def make_extension(root: Path) -> Path:
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-extension\ndescription: Read local demonstration documents\n"
        "risk_class: R1\nallowed_tools: [read_file]\n---\n\n# Demo extension\n",
        encoding="utf-8",
    )
    (root / "hex-extension.json").write_text(json.dumps({
        "id": "com.example.demo", "name": "Demo Extension", "version": "1.0.0",
        "description": "A safe test extension", "category": "Coding", "permissions": [],
        "skills": ["skills/*/SKILL.md"],
    }), encoding="utf-8")
    return root


def registry_server(version: str = "1.2.3") -> dict:
    return {
        "name": "io.github.example/weather",
        "description": "Read public weather forecasts.",
        "version": version,
        "title": "Weather",
        "repository": {"url": "https://github.com/example/weather"},
        "remotes": [{
            "type": "streamable-http",
            "url": "https://mcp.example.com/weather",
            "headers": [{
                "name": "Authorization", "description": "Weather API token",
                "isRequired": True, "isSecret": True,
            }],
        }],
    }


class TestMarketplace(unittest.TestCase):
    def setUp(self):
        self.dns = patch("harness_core.extensions.marketplace.socket.getaddrinfo", return_value=[
            (2, 1, 6, "", ("93.184.216.34", 443)),
        ])
        self.dns.start()
        self.addCleanup(self.dns.stop)

    def test_registry_search_requests_latest_and_preserves_cursor(self):
        requests = []

        def transport(url, headers, timeout):
            requests.append(url)
            if "cursor=" in url:
                return {"servers": [], "metadata": {"nextCursor": None}}
            return {
                "servers": [{"server": registry_server(), "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": "active", "isLatest": True, "updatedAt": "2026-11-29T00:00:00Z",
                    }
                }}],
                "metadata": {"nextCursor": "opaque-cursor"},
            }

        client = RegistryClient(transport=transport)
        first = client.search("weather", limit=50)
        self.assertEqual(first["nextCursor"], "opaque-cursor")
        self.assertTrue(first["entries"][0]["installable"])
        client.search("weather", cursor="opaque-cursor", limit=50)
        self.assertIn("version=latest", requests[0])
        self.assertIn("limit=50", requests[0])
        self.assertIn("search=weather", requests[0])
        self.assertIn("cursor=opaque-cursor", requests[1])
        self.assertIn("version=latest", requests[1])

    def test_registry_secret_inputs_become_keychain_references(self):
        manifest, reason = registry_entry_to_manifest(registry_server(), "https://registry.modelcontextprotocol.io")
        self.assertEqual(reason, "")
        self.assertEqual(manifest["permissions"], ["mcp:http", "secrets"])
        self.assertEqual(manifest["secrets"][0]["key"], "authorization")
        self.assertEqual(manifest["mcpServers"]["remote"]["headers"]["Authorization"], "${secret:authorization}")
        self.assertNotIn("value", json.dumps(manifest))

    def test_registry_rejects_packages_secret_urls_and_inactive_entries(self):
        package = registry_server()
        package.pop("remotes")
        package["packages"] = [{"registryType": "npm", "identifier": "weather", "version": "1.2.3", "transport": "stdio"}]
        _, reason = registry_entry_to_manifest(package, "https://registry.example.com")
        self.assertIn("Package execution", reason)

        secret_url = registry_server()
        secret_url["remotes"][0]["url"] = "https://mcp.example.com/{token}"
        secret_url["remotes"][0]["variables"] = [{"name": "token", "isSecret": True, "isRequired": True}]
        with self.assertRaises(MarketplaceError):
            registry_entry_to_manifest(secret_url, "https://registry.example.com")

        payload = {"servers": [{"server": registry_server(), "_meta": {
            "io.modelcontextprotocol.registry/official": {"status": "deprecated", "isLatest": True}
        }}], "metadata": {}}
        client = RegistryClient(transport=lambda *args: payload)
        self.assertEqual(client.search()["entries"], [])

    def test_registry_search_truncates_long_prose_and_skips_malformed_rows(self):
        long_entry = registry_server("1.2.0")
        long_entry["description"] = "Detailed server documentation " * 20
        long_entry["remotes"][0]["headers"][0]["description"] = "Bearer token " * 25
        long_entry["remotes"][0]["url"] = "https://unresolvable.invalid/mcp"

        bad_version = registry_server("not-a-semver")
        bad_version["name"] = "io.github.example/bad-ver"

        stale_old = registry_server("0.9.0")
        payload = {
            "servers": [
                {"server": stale_old, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": False}}},
                {"server": bad_version, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}}},
                {"server": long_entry, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}}},
            ],
            "metadata": {},
        }
        client = RegistryClient(transport=lambda *args: payload)
        result = client.search("weather")
        self.assertEqual(len(result["entries"]), 1)
        entry = result["entries"][0]
        self.assertEqual(entry["version"], "1.2.0")
        self.assertTrue(entry["installable"])
        self.assertLessEqual(len(entry["description"]), 280)
        self.assertTrue(entry["description"].endswith("…"))

    def test_registry_detail_encodes_names_and_rejects_mismatched_versions(self):
        requests = []

        def transport(url, headers, timeout):
            requests.append(url)
            return {"server": registry_server("2.0.0"), "_meta": {
                "io.modelcontextprotocol.registry/official": {"status": "active"}
            }}

        client = RegistryClient(transport=transport)
        manifest = client.detail("io.github.example/weather", "latest")
        self.assertEqual(manifest["version"], "2.0.0")
        self.assertIn("io.github.example%2Fweather/versions/latest", requests[0])
        with self.assertRaises(MarketplaceError):
            client.detail("io.github.example/weather", "1.0.0")

    def test_public_url_validation_rejects_private_hosts_and_credentials(self):
        for url in ("http://example.com", "https://user:pass@example.com", "https://example.com/#fragment"):
            with self.assertRaises(MarketplaceError):
                validate_public_https_url(url)
        with patch("harness_core.extensions.marketplace.socket.getaddrinfo", return_value=[
            (2, 1, 6, "", ("127.0.0.1", 443)),
        ]):
            with self.assertRaises(MarketplaceError):
                validate_public_https_url("https://localhost.example.com")

    def test_persisted_source_urls_reject_query_parameters(self):
        source_url = "https://example.com/repository.git?access_token=redacted"
        registry_url = "https://registry.example.com?access_token=redacted"
        with self.assertRaisesRegex(MarketplaceError, "query parameters"):
            validate_public_https_url(source_url, resolve=False, allow_query=False)
        self.assertEqual(
            validate_public_https_url(
                "https://example.com/v0.1/servers?search=docs", resolve=False
            ),
            "https://example.com/v0.1/servers?search=docs",
        )
        with self.assertRaises(MarketplaceError):
            validate_source_descriptor({"kind": "git", "url": source_url})
        with self.assertRaises(MarketplaceError):
            validate_source_descriptor({
                "kind": "mcp-registry",
                "registryUrl": registry_url,
                "serverName": "io.example/weather",
                "version": "latest",
            })
        with self.assertRaises(MarketplaceError):
            RegistryClient(registry_url, transport=lambda *args: {})
        with tempfile.TemporaryDirectory() as temporary:
            catalog = SourceCatalog(Path(temporary) / "sources.json")
            with self.assertRaises(MarketplaceError):
                catalog.add("skills", "Agent Skills", source_url)
            self.assertFalse(catalog.path.exists())

    def test_source_catalog_is_atomic_and_secret_free(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sources.json"
            catalog = SourceCatalog(path)
            catalog.add("skills", "Agent Skills", "https://github.com/example/skills.git", "main")
            self.assertEqual([item.kind for item in catalog.list()], ["mcp-registry", "git"])
            self.assertEqual(catalog.list()[1].ref, "main")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            catalog.remove("skills")
            self.assertEqual(len(catalog.list()), 1)
            with self.assertRaises(MarketplaceError):
                catalog.add("official", "Override", "https://example.com")

    def test_atomic_json_rejects_symlink_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "outside.json"
            target.write_text("{}")
            link = root / "sources.json"
            link.symlink_to(target)
            with self.assertRaises(MarketplaceError):
                atomic_write_json(link, {"version": 1})
            self.assertEqual(target.read_text(), "{}")

    def test_source_catalog_rejects_unsafe_or_unknown_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sources.json"
            catalog = SourceCatalog(path)
            catalog.add("skills", "Agent Skills", "https://github.com/example/skills.git")
            payload = json.loads(path.read_text())
            payload["sources"][0]["credential"] = "must-not-be-accepted"
            path.write_text(json.dumps(payload))
            with self.assertRaises(MarketplaceError):
                catalog.list()
            payload["sources"][0].pop("credential")
            payload["version"] = True
            path.write_text(json.dumps(payload))
            with self.assertRaises(MarketplaceError):
                catalog.list()

    @unittest.skipUnless(shutil.which("git"), "git is required")
    def test_real_git_exact_commit_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = root / "repository"
            repository.mkdir()
            subprocess.run(["git", "init", "--quiet", str(repository)], check=True)
            subprocess.run(["git", "-C", str(repository), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repository), "config", "user.name", "Test"], check=True)
            make_extension(repository)
            subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repository), "commit", "--quiet", "-m", "first"], check=True)
            commit = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"], text=True).strip()
            (repository / "later.txt").write_text("later")
            subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repository), "commit", "--quiet", "-m", "second"], check=True)
            original = _run_git
            original_run = subprocess.run

            def allow_local_fixture(args, **kwargs):
                cleaned = []
                index = 0
                while index < len(args):
                    if args[index:index + 2] == ["-c", "protocol.file.allow=never"]:
                        index += 2
                    else:
                        cleaned.append(args[index])
                        index += 1
                return original_run(cleaned, **kwargs)

            clone = root / "clone"
            with patch("harness_core.extensions.marketplace.subprocess.run", side_effect=allow_local_fixture):
                _clone_git(str(repository), commit, clone)
            self.assertEqual(_run_git(["-C", str(clone), "rev-parse", "HEAD"]), commit)
            self.assertFalse((clone / "later.txt").exists())
            self.assertTrue((clone / "hex-extension.json").is_file())


class TestMarketplaceLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hex_home = self.root / "hex"
        self.data = self.hex_home / "data"
        self.data.mkdir(parents=True)
        from harness_core.cognition.skillspector import SkillSpectorScanner
        from harness_core.storage.db import LedgerStore

        from harness_core.extensions.store import ExtensionStore
        from harness_core.gateway import ToolGateway

        self.ledger = LedgerStore(self.data / "ledger.db")
        self.gateway = ToolGateway(self.ledger)
        self.manager = ExtensionManager(
            self.ledger, self.gateway, SkillSpectorScanner(self.ledger),
            ExtensionStore(self.hex_home / "extensions"),
            transport_factory=lambda spec: FakeTransport(spec), workspace_root=self.root / "workspace",
        )

    def tearDown(self):
        self.manager.close()
        self.ledger.close()
        self.tmp.cleanup()

    def materialize(self, source, destination):
        original = self.root / "git-source"
        if original.exists():
            shutil.rmtree(original)
        shutil.copytree(self.source, original)
        return original, json.loads((original / "hex-extension.json").read_text()), {
            "source_kind": "git", "source_ref": "https://github.com/example/demo.git#" + "a" * 40,
        }

    def test_git_install_update_requires_reapproval_and_lock_sync_is_disabled(self):
        self.source = make_extension(self.root / "source")
        with patch("harness_core.extensions.lifecycle.materialize_source", side_effect=self.materialize):
            installed = self.manager.install_source({"kind": "git", "url": "https://github.com/example/demo.git", "path": "."})
            self.assertEqual(installed["source_kind"], "git")
            self.assertEqual(installed["status"], "candidate")
            self.manager.set_enabled(installed["id"], True, approve=True)
            updated = self.manager.update(installed["id"])
            self.assertFalse(updated["enabled"])
            self.assertEqual(updated["status"], "candidate")
            with self.assertRaises(Exception):
                self.manager.set_enabled(installed["id"], True)

            lock = self.manager.write_lock()
            self.assertEqual(lock["extensionCount"], 1)
            payload = self.manager.read_lock()
            self.assertRegex(payload["extensions"][installed["id"]]["source"]["ref"], r"^[0-9a-f]{40}$")
            self.assertNotIn("credential", json.dumps(payload).lower())
            self.manager.uninstall(installed["id"])
            synced = self.manager.sync_lock()
            self.assertEqual(synced["installed"], [installed["id"]])
            self.assertFalse(self.manager.get(installed["id"])["enabled"])

    def test_local_lock_rejects_extra_fields_and_restores_candidate(self):
        source = make_extension(self.root / "source")
        installed = self.manager.install_local(source)
        self.manager.write_lock()
        self.manager.uninstall(installed["id"])
        self.assertEqual(self.manager.sync_lock()["installed"], [installed["id"]])
        self.assertEqual(self.manager.get(installed["id"])["status"], "candidate")
        payload = self.manager.read_lock()
        payload["extensions"][installed["id"]]["credential"] = "must-not-be-accepted"
        atomic_write_json(self.manager.lockfile_path, payload)
        with self.assertRaises(Exception):
            self.manager.sync_lock()

    def test_stale_revision_does_not_materialize_remote_source(self):
        with patch("harness_core.extensions.lifecycle.materialize_source") as materialize:
            with self.assertRaises(Exception):
                self.manager.install_source({"kind": "git", "url": "https://example.com/repo.git"}, expected_revision="sha256:stale")
            materialize.assert_not_called()

    def test_update_removes_stale_skill_revisions(self):
        self.source = make_extension(self.root / "source")
        with patch("harness_core.extensions.lifecycle.materialize_source", side_effect=self.materialize):
            installed = self.manager.install_source({"kind": "git", "url": "https://github.com/example/demo.git"})
            old_revision = self.manager.get(installed["id"])["skills"][0]["bundle_sha256"]
            old_root = self.source / "skills" / "demo"
            new_root = self.source / "skills" / "renamed"
            old_root.rename(new_root)
            skill_file = new_root / "SKILL.md"
            skill_file.write_text(skill_file.read_text().replace("name: demo-extension", "name: renamed-extension"))
            self.manager.update(installed["id"])
        detail = self.manager.get(installed["id"])
        self.assertEqual([skill["name"] for skill in detail["skills"]], ["renamed-extension"])
        self.assertNotEqual(detail["skills"][0]["bundle_sha256"], old_revision)
        self.assertFalse(any(skill["bundle_sha256"] == old_revision for skill in self.ledger.list_skills()))

    def test_failed_update_restores_files_and_skill_rows(self):
        self.source = make_extension(self.root / "source")
        with patch("harness_core.extensions.lifecycle.materialize_source", side_effect=self.materialize):
            installed = self.manager.install_source({"kind": "git", "url": "https://github.com/example/demo.git"})
            before = self.manager.get(installed["id"])
            manifest_path = self.source / "hex-extension.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["version"] = "2.0.0"
            manifest_path.write_text(json.dumps(manifest))
            with patch.object(self.ledger, "upsert_extension", side_effect=RuntimeError("ledger unavailable")):
                with self.assertRaises(RuntimeError):
                    self.manager.update(installed["id"])
        after = self.manager.get(installed["id"])
        self.assertEqual(after["version"], before["version"])
        self.assertEqual(after["manifest_sha256"], before["manifest_sha256"])
        self.assertEqual(after["skills"][0]["bundle_sha256"], before["skills"][0]["bundle_sha256"])
        self.assertEqual(after["skills"][0]["status"], before["skills"][0]["status"])

    def test_post_upsert_failure_restores_disabled_ledger_record(self):
        self.source = make_extension(self.root / "source")
        with patch("harness_core.extensions.lifecycle.materialize_source", side_effect=self.materialize):
            installed = self.manager.install_source({"kind": "git", "url": "https://github.com/example/demo.git"})
            before = self.manager.get(installed["id"])
            manifest_path = self.source / "hex-extension.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["version"] = "2.0.0"
            manifest_path.write_text(json.dumps(manifest))
            with patch.object(self.manager, "list", side_effect=RuntimeError("catalog unavailable")):
                with self.assertRaises(RuntimeError):
                    self.manager.update(installed["id"])
        after = self.manager.get(installed["id"])
        self.assertEqual(after["version"], before["version"])
        self.assertEqual(after["manifest_sha256"], before["manifest_sha256"])
        self.assertFalse(after["enabled"])
        self.assertEqual(after["status"], "disabled")

    def test_lockfile_rejects_unpinned_and_secret_bearing_sources(self):
        self.source = make_extension(self.root / "source")
        with patch("harness_core.extensions.lifecycle.materialize_source", side_effect=self.materialize):
            installed = self.manager.install_source({"kind": "git", "url": "https://github.com/example/demo.git"})
        self.manager.write_lock()
        original = self.manager.read_lock()
        entry = original["extensions"][installed["id"]]
        variants = []
        item = json.loads(json.dumps(entry)); item["source"]["ref"] = "main"; variants.append(item)
        item = json.loads(json.dumps(entry)); item["source"]["token"] = "secret"; variants.append(item)
        item = json.loads(json.dumps(entry)); item["sourceRef"] = "inconsistent"; variants.append(item)
        item = json.loads(json.dumps(entry)); item.update(sourceKind="registry", sourceRef="https://registry.example.com#io.github.example/weather@latest", source={"kind": "mcp-registry", "registryUrl": "https://registry.example.com", "serverName": "io.github.example/weather", "version": "latest"}); variants.append(item)
        item = json.loads(json.dumps(entry)); item.update(sourceKind="local", sourceRef="relative", source={"kind": "local", "path": "relative"}); variants.append(item)
        for variant in variants:
            payload = json.loads(json.dumps(original))
            payload["extensions"][installed["id"]] = variant
            atomic_write_json(self.manager.lockfile_path, payload)
            with self.assertRaises(Exception):
                self.manager.read_lock()


if __name__ == "__main__":
    unittest.main()
