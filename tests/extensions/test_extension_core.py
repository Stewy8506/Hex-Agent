from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.client.cli import build_parser
from harness_core.cognition.prompt_builder import build_skills_index
from harness_core.cognition.skillspector import SkillSpectorScanner
from harness_core.storage.db import LedgerStore

from harness_core.extensions.lifecycle import (
    ExtensionActivationError,
    ExtensionConflictError,
    ExtensionManager,
)
from harness_core.extensions.manifest import ExtensionManifestError, load_manifest
from harness_core.extensions.secrets import set_secret
from harness_core.extensions.store import ExtensionStore
from harness_core.gateway import ToolGateway


class FakeTransport:
    def __init__(self, spec=None):
        self.spec = spec or {}
        self.closed = False

    def send_request(self, method, params=None, timeout=30.0):
        if method == "initialize":
            return {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "extension-test", "version": "1.0.0"},
            }
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "read_docs",
                        "description": "Read extension documentation",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}
        raise ValueError(method)

    def send_notification(self, method, params=None):
        pass

    def close(self):
        self.closed = True


def make_extension(root: Path, *, with_server: bool = False, with_secret: bool = False) -> Path:
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-extension\ndescription: Read local demonstration documents\n"
        "risk_class: R1\nallowed_tools: [read_file]\n---\n\n"
        "# Demo extension\n\nRead the requested local documentation and summarize it.\n",
        encoding="utf-8",
    )
    manifest = {
        "id": "com.example.demo",
        "name": "Demo Extension",
        "version": "1.0.0",
        "description": "A safe test extension",
        "category": "Coding",
        "permissions": ["mcp:stdio"] if with_server else [],
        "skills": ["skills/*/SKILL.md"],
    }
    if with_server:
        manifest["mcpServers"] = {
            "docs": {"command": ["python", "-m", "demo_server"], "env": {}}
        }
    if with_secret:
        manifest["permissions"].append("secrets")
        manifest["secrets"] = [{"key": "api_key", "label": "API key", "required": True}]
        manifest["mcpServers"]["docs"]["env"] = {"DEMO_API_KEY": "${secret:api_key}"}
    (root / "hex-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


class TestExtensionCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hex_home = self.root / "hex"
        self.data = self.hex_home / "data"
        self.data.mkdir(parents=True)
        self.ledger = LedgerStore(self.data / "ledger.db")
        self.gateway = ToolGateway(self.ledger)
        self.transports = []
        self.manager = ExtensionManager(
            self.ledger,
            self.gateway,
            SkillSpectorScanner(self.ledger),
            ExtensionStore(self.hex_home / "extensions"),
            transport_factory=self._transport,
        )

    def tearDown(self):
        self.manager.close()
        self.ledger.close()
        self.tmp.cleanup()

    def _transport(self, spec):
        transport = FakeTransport(spec)
        self.transports.append(transport)
        return transport

    def test_install_requires_approval_and_disable_removes_live_tools(self):
        source = make_extension(self.root / "source", with_server=True)
        installed = self.manager.install_local(source)
        self.assertFalse(installed["enabled"])
        self.assertEqual(installed["status"], "candidate")
        self.assertNotIn("ext:com.example.demo:docs__read_docs", self.gateway.tools)

        with self.assertRaises(ExtensionActivationError):
            self.manager.set_enabled("com.example.demo", True)
        active = self.manager.set_enabled("com.example.demo", True, approve=True)
        self.assertTrue(active["enabled"])
        self.assertIn("ext:com.example.demo:docs__read_docs", self.gateway.tools)
        self.assertEqual(self.manager.health("com.example.demo")["status"], "ok")

        disabled = self.manager.set_enabled("com.example.demo", False)
        self.assertFalse(disabled["enabled"])
        self.assertNotIn("ext:com.example.demo:docs__read_docs", self.gateway.tools)
        self.assertTrue(self.transports[0].closed)

        self.assertTrue(self.manager.uninstall("com.example.demo")["uninstalled"])
        self.assertIsNone(self.ledger.get_extension("com.example.demo"))
        self.assertFalse(self.manager.store.exists("com.example.demo"))

    def test_secrets_are_keychain_only_and_never_in_detail_json(self):
        source = make_extension(self.root / "source", with_server=True, with_secret=True)
        self.manager.install_local(source)
        values = {}
        with (
            patch("harness_core.extensions.secrets.store_secret", side_effect=lambda service, account, value: values.__setitem__(account, value)),
            patch("harness_core.extensions.secrets.get_secret", side_effect=lambda service, account: values.get(account)),
            patch("harness_core.extensions.secrets.delete_secret", side_effect=lambda service, account: values.pop(account, None) is not None),
        ):
            with self.assertRaises(ExtensionActivationError):
                self.manager.set_enabled("com.example.demo", True, approve=True)
            set_secret("com.example.demo", "api_key", "super-secret-value", load_manifest(source))
            self.manager.set_enabled("com.example.demo", True, approve=True)
            self.assertEqual(self.transports[0].spec["env"]["DEMO_API_KEY"], "super-secret-value")
            detail = self.manager.get("com.example.demo")
            self.assertTrue(detail["secrets"][0]["configured"])
            self.assertNotIn("super-secret-value", json.dumps(detail))
            self.assertNotIn("super-secret-value", (self.manager.store.root / "com.example.demo" / "hex-extension.json").read_text())
            self.manager.uninstall("com.example.demo")
            self.assertEqual(values, {})

    def test_mcp_only_extension_can_install_and_activate(self):
        root = self.root / "mcp-only"
        root.mkdir()
        manifest = {
            "id": "com.example.mcp-only",
            "name": "MCP Only",
            "version": "1.0.0",
            "permissions": ["mcp:stdio"],
            "mcpServers": {"docs": {"command": ["python", "-m", "demo_server"]}},
        }
        (root / "hex-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
        installed = self.manager.install_local(root)
        self.assertEqual(installed["status"], "candidate")
        self.manager.set_enabled("com.example.mcp-only", True, approve=True)
        self.assertIn("ext:com.example.mcp-only:docs__read_docs", self.gateway.tools)

    def test_manifest_rejects_shell_commands_and_literal_credentials(self):
        root = make_extension(self.root / "source", with_server=True, with_secret=True)
        path = root / "hex-extension.json"
        manifest = json.loads(path.read_text())
        manifest["mcpServers"]["docs"]["command"] = "python -m demo_server"
        path.write_text(json.dumps(manifest))
        with self.assertRaises(ExtensionManifestError):
            self.manager.install_local(root)

        manifest["mcpServers"]["docs"]["command"] = ["python", "-m", "demo_server"]
        manifest["mcpServers"]["docs"]["env"] = {"DEMO_API_KEY": "literal-secret"}
        path.write_text(json.dumps(manifest))
        with self.assertRaises(ExtensionManifestError):
            self.manager.install_local(root)

    def test_store_rejects_symlinks_and_preserves_atomic_replacement(self):
        source = make_extension(self.root / "source")
        outside = self.root / "outside.txt"
        outside.write_text("outside")
        (source / "linked.txt").symlink_to(outside)
        with self.assertRaises(ExtensionManifestError):
            self.manager.store.stage(source)

        (source / "linked.txt").unlink()
        self.manager.install_local(source)
        replacement, _ = self.manager.store.stage(source)
        target = self.manager.store.atomic_swap("com.example.demo", replacement)
        self.assertTrue((target / "skills" / "demo" / "SKILL.md").is_file())
        with self.assertRaises(ExtensionConflictError):
            self.manager.install_local(source)

    def test_enabled_extension_skills_enter_prompt_index(self):
        source = make_extension(self.root / "source")
        self.manager.install_local(source, enable=True)
        index = build_skills_index(
            self.root / "workspace",
            global_home=self.hex_home,
            extension_roots=self.manager.skill_roots(),
        )
        self.assertIn("demo-extension", index)
        self.manager.set_enabled("com.example.demo", False)
        index = build_skills_index(
            self.root / "workspace",
            global_home=self.hex_home,
            extension_roots=self.manager.skill_roots(),
        )
        self.assertNotIn("demo-extension", index)

    def test_declarative_themes_and_cards_are_strictly_validated(self):
        root = make_extension(self.root / "source", with_server=True)
        path = root / "hex-extension.json"
        manifest = json.loads(path.read_text())
        manifest["permissions"] += ["theme", "structured-cards"]
        manifest["themes"] = [{
            "id": "demo-dark", "name": "Demo Dark", "description": "Native tokens",
            "colors": {"accent": "#8FBF93", "background": "#101010"},
        }]
        manifest["structuredCards"] = [{
            "toolName": "ext:com.example.demo:docs__read_docs", "title": "Documentation",
            "fields": [{"label": "Path", "path": "document.path", "type": "text"}],
        }]
        path.write_text(json.dumps(manifest))
        self.assertEqual(load_manifest(root)["themes"][0]["colors"]["accent"], "#8fbf93")

        invalid = json.loads(json.dumps(manifest))
        invalid["themes"][0]["colors"]["accent"] = "red"
        invalid["themes"][0]["css"] = "body { display:none }"
        path.write_text(json.dumps(invalid))
        with self.assertRaises(ExtensionManifestError):
            load_manifest(root)

        for mutate in (
            lambda value: value["permissions"].remove("theme"),
            lambda value: value["permissions"].remove("structured-cards"),
            lambda value: value["structuredCards"][0].update(toolName="ext:other:docs__read_docs"),
            lambda value: value["structuredCards"][0].update(toolName="read_docs"),
            lambda value: value["structuredCards"][0]["fields"][0].update(path="../secret"),
            lambda value: value["structuredCards"][0]["fields"][0].update(type="html"),
            lambda value: value["structuredCards"][0].update(script="alert(1)"),
        ):
            invalid = json.loads(json.dumps(manifest))
            mutate(invalid)
            path.write_text(json.dumps(invalid))
            with self.assertRaises(ExtensionManifestError):
                load_manifest(root)

    def test_presentation_requires_enabled_integrity_verified_extension(self):
        source = make_extension(self.root / "source", with_server=True)
        path = source / "hex-extension.json"
        manifest = json.loads(path.read_text())
        manifest["permissions"] += ["theme", "structured-cards"]
        manifest["themes"] = [{"id": "demo", "name": "Demo", "colors": {"accent": "#8fbf93"}}]
        manifest["structuredCards"] = [{
            "toolName": "ext:com.example.demo:docs__read_docs", "title": "Docs",
            "fields": [{"label": "Path", "path": "path", "type": "text"}],
        }]
        path.write_text(json.dumps(manifest))
        self.manager.install_local(source)
        self.assertEqual(self.manager.presentation(), {"themes": [], "structuredCards": []})
        self.manager.set_enabled("com.example.demo", True, approve=True)
        presentation = self.manager.presentation()
        self.assertEqual(len(presentation["themes"]), 1)
        self.assertEqual(presentation["structuredCards"][0]["extensionId"], "com.example.demo")
        self.manager.set_enabled("com.example.demo", False)
        self.assertEqual(self.manager.presentation(), {"themes": [], "structuredCards": []})
        self.manager.set_enabled("com.example.demo", True, approve=True)
        installed = self.manager.store.root / "com.example.demo" / "hex-extension.json"
        tampered = json.loads(installed.read_text())
        tampered["themes"][0]["colors"]["accent"] = "#ffffff"
        installed.write_text(json.dumps(tampered))
        self.assertEqual(self.manager.presentation(), {"themes": [], "structuredCards": []})

    def test_revision_and_cli_parser(self):
        revision = self.manager.revision
        with self.assertRaises(ExtensionConflictError):
            self.manager.install_local(self.root / "missing", expected_revision="sha256:stale")
        self.assertEqual(self.manager.revision, revision)
        args = build_parser(str(self.data)).parse_args(["extensions", "install", "/tmp/demo", "--enable"])
        self.assertEqual(args.extensions_cmd, "install")
        self.assertTrue(args.enable)


if __name__ == "__main__":
    unittest.main()
