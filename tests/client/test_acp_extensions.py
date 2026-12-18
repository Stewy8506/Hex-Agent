from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness_core.client.acp import ACPServer
from harness_core.cognition.skillspector import SkillSpectorScanner
from harness_core.storage.db import LedgerStore

from harness_core.extensions.lifecycle import ExtensionManager
from harness_core.extensions.store import ExtensionStore
from harness_core.gateway import ToolGateway


class TestAcpExtensions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ledger = LedgerStore(self.root / "data" / "ledger.db")
        self.gateway = ToolGateway(self.ledger)
        self.manager = ExtensionManager(
            self.ledger,
            self.gateway,
            SkillSpectorScanner(self.ledger),
            ExtensionStore(self.root / "hex" / "extensions"),
        )
        self.server = ACPServer(
            orchestrator=SimpleNamespace(
                ledger=self.ledger,
                gateway=self.gateway,
                extensions=self.manager,
            ),
            workspace_root=self.root,
            config_dir=self.root / "hex",
        )
        self.notifications: list[dict] = []
        self.server._emit = self.notifications.append
        self.source = self.root / "source"
        skill = self.source / "skills" / "demo"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: acp-extension\ndescription: ACP extension test skill\n"
            "risk_class: R1\nallowed_tools: [read_file]\n---\n\nRead local files.\n",
            encoding="utf-8",
        )
        (self.source / "hex-extension.json").write_text(
            json.dumps({
                "id": "com.example.acp",
                "name": "ACP Extension",
                "version": "1.0.0",
                "description": "Lifecycle contract test",
                "category": "Coding",
                "permissions": ["secrets"],
                "skills": ["skills/*/SKILL.md"],
                "secrets": [{"key": "api_key", "label": "API key", "required": False}],
            }),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.manager.close()
        self.ledger.close()
        self.tmp.cleanup()

    def request(self, method: str, params: dict | None = None) -> dict:
        return self.server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params or {},
        })

    def test_lifecycle_requires_approval_and_emits_safe_notifications(self) -> None:
        installed = self.request("extensions/install", {"path": str(self.source)})["result"]
        extension_id = installed["extension"]["id"]
        self.assertEqual(installed["extension"]["status"], "candidate")
        self.assertFalse(installed["extension"]["enabled"])
        duplicate = self.request("extensions/install", {"path": str(self.source)})
        self.assertNotEqual(duplicate["error"]["code"], -32002)

        denied = self.request("extensions/setEnabled", {"extensionId": extension_id, "enabled": True})
        self.assertIn("error", denied)
        self.assertIn("approval", denied["error"]["message"])

        revision = installed["revision"]
        stale = self.request("extensions/setEnabled", {
            "extensionId": extension_id,
            "enabled": False,
            "expectedRevision": "sha256:stale",
        })
        self.assertEqual(stale["error"]["code"], -32002)

        enabled = self.request("extensions/setEnabled", {
            "extensionId": extension_id,
            "enabled": True,
            "approve": True,
            "expectedRevision": revision,
        })
        self.assertTrue(enabled["result"]["extension"]["enabled"])
        skills = self.request("skills/list", {"extensionId": extension_id, "status": "active"})
        self.assertEqual([item["id"] for item in skills["result"]["skills"]], ["skl_acp-extension"])
        all_skills = self.request("skills/list", {})
        self.assertTrue(
            any(item["id"].startswith("builtin:") for item in all_skills["result"]["skills"])
        )

        listed = self.request("extensions/list")["result"]
        self.assertEqual(listed["extensions"][0]["secretCount"], 1)
        self.assertEqual(listed["extensions"][0]["skillCount"], 1)
        self.assertEqual(listed["presentation"], {"themes": [], "structuredCards": []})
        self.assertNotIn("super-secret-value", json.dumps(listed))
        self.assertTrue(all(note["method"] == "extensions/changed" for note in self.notifications))
        self.assertTrue(all(set(note["params"]) == {"revision"} for note in self.notifications))

        removed = self.request("extensions/uninstall", {"extensionId": extension_id})
        self.assertTrue(removed["result"]["uninstalled"])
        self.assertEqual(self.request("extensions/list")["result"]["extensions"], [])

    def test_discovery_update_sources_and_lock_are_typed_and_secret_free(self) -> None:
        invalid = self.request("extensions/search", {"query": "weather", "limit": 0})
        self.assertEqual(invalid["error"]["code"], -32602)
        with patch.object(self.manager, "search", return_value={
            "entries": [{"id": "io.example.weather", "name": "Weather", "installable": True}],
            "nextCursor": None, "sources": [{"id": "official", "name": "Official MCP Registry", "kind": "mcp-registry"}],
        }) as search:
            result = self.request("extensions/search", {"query": "weather", "limit": 10})["result"]
            self.assertEqual(result["entries"][0]["id"], "io.example.weather")
            search.assert_called_once_with("weather", cursor=None, limit=10)

        installed = self.request("extensions/install", {"path": str(self.source)})["result"]
        extension_id = installed["extension"]["id"]
        with patch.object(self.manager, "check_updates", return_value={"updates": [], "revision": self.manager.revision}):
            self.assertEqual(self.request("extensions/updates/check")["result"]["updates"], [])
        with patch.object(self.manager, "update", side_effect=lambda extension_id, **kwargs: self.manager.get(extension_id)):
            updated = self.request("extensions/update", {"extensionId": extension_id})["result"]
            self.assertEqual(updated["extension"]["id"], extension_id)

        locked = self.request("extensions/lock")["result"]
        self.assertEqual(locked["extensionCount"], 1)
        lock_path = self.root / ".hex" / "extensions.lock.json"
        self.assertTrue(lock_path.is_file())
        self.assertNotIn("secret", lock_path.read_text().lower())
        read = self.request("extensions/lock/read")["result"]
        self.assertEqual(read["extensions"][extension_id]["version"], "1.0.0")

        added = self.request("extensions/sources/add", {
            "id": "skills", "name": "Agent Skills", "url": "https://github.com/example/skills.git",
        })["result"]
        self.assertEqual(len(added["sources"]), 2)
        removed = self.request("extensions/sources/remove", {"id": "skills"})["result"]
        self.assertEqual(len(removed["sources"]), 1)

    def test_remote_install_rejects_implicit_enable_and_unknown_source_fields(self) -> None:
        base = {"kind": "git", "url": "https://github.com/example/demo.git"}
        implicit = self.request("extensions/install", {"source": base, "enable": True})
        self.assertIn("separate approval", implicit["error"]["message"])
        unknown = self.request("extensions/install", {"source": {**base, "credential": "forbidden"}})
        self.assertEqual(unknown["error"]["code"], -32602)

    def test_credentials_are_write_only_and_never_echoed(self) -> None:
        self.manager.install_local(self.source)
        values: dict[str, str] = {}
        secret = "acp-secret-that-must-not-cross-the-wire"
        with (
            patch("harness_core.extensions.secrets.store_secret", side_effect=lambda service, account, value: values.__setitem__(account, value)),
            patch("harness_core.extensions.secrets.get_secret", side_effect=lambda service, account: values.get(account)),
            patch("harness_core.extensions.secrets.delete_secret", side_effect=lambda service, account: values.pop(account, None) is not None),
        ):
            response = self.request("extensions/credentials/set", {
                "extensionId": "com.example.acp",
                "key": "api_key",
                "credential": secret,
            })
            self.assertTrue(response["result"]["configured"])
            self.assertNotIn(secret, json.dumps(response))
            self.assertNotIn(secret, json.dumps(self.notifications))

            detail = self.request("extensions/get", {"extensionId": "com.example.acp"})["result"]
            self.assertTrue(detail["extension"]["secrets"][0]["configured"])
            self.assertNotIn(secret, json.dumps(detail))
            self.assertNotIn(secret, (self.source / "hex-extension.json").read_text())

            deleted = self.request("extensions/credentials/delete", {
                "extensionId": "com.example.acp",
                "key": "api_key",
            })
            self.assertTrue(deleted["result"]["changed"])
            self.assertFalse(deleted["result"]["configured"])
            self.assertEqual(values, {})


if __name__ == "__main__":
    unittest.main()
