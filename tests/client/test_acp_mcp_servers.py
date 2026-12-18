"""MCP server management ACP tests: mcp/servers/list, save, and remove.

Standalone `mcp_servers` entries live in config.yaml; the desktop manages them
through these methods. Extension-declared servers keep their `ext:` namespace
and are out of scope here.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness_core.client.acp import ACPServer

GLOBAL_CONFIG = """\
model:
  cloud_provider: gemini
totally_unrelated:
  keep_me: true
mcp_servers:
  docs:
    command: [npx, -y, docs-mcp]
    env:
      DOCS_TOKEN: plain
"""

PROJECT_CONFIG = """\
mcp_servers:
  docs:
    env:
      DOCS_TOKEN: project
  search:
    url: https://mcp.example.test/sse
    headers:
      Authorization: Bearer x
"""


def _req(id_, method, params=None):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


class FakeGateway:
    def __init__(self) -> None:
        self.mcp_servers: dict = {}
        self.unregistered: list[str] = []

    def register_mcp_server(self, adapter, **kwargs) -> list[str]:  # pragma: no cover - replaced by patch
        return []

    def unregister_mcp_server(self, server_id: str) -> list[str]:
        self.unregistered.append(server_id)
        self.mcp_servers.pop(server_id, None)
        return []


class TestMcpServersSurface(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.global_dir = root / "global"
        self.ws = root / "ws"
        (self.ws / ".hex").mkdir(parents=True)
        self.global_dir.mkdir()
        self.global_cfg = self.global_dir / "config.yaml"
        self.project_cfg = self.ws / ".hex" / "config.yaml"
        self.global_cfg.write_text(GLOBAL_CONFIG, encoding="utf-8")
        self.project_cfg.write_text(PROJECT_CONFIG, encoding="utf-8")
        self.gateway = FakeGateway()
        self.server = ACPServer(
            orchestrator=SimpleNamespace(gateway=self.gateway),
            workspace_root=self.ws,
            config_dir=self.global_dir,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, method, params=None) -> dict:
        response = self.server.handle_request(_req(1, method, params))
        self.assertNotIn("error", response, response.get("error"))
        return response["result"]

    def _list(self) -> dict:
        return self._call("mcp/servers/list")

    def test_list_merges_scopes_and_reports_transport(self) -> None:
        listing = self._list()
        self.assertEqual(Path(listing["configPath"]), self.global_cfg.resolve())
        self.assertEqual(Path(listing["projectConfigPath"]), self.project_cfg.resolve())
        servers = {server["id"]: server for server in listing["servers"]}
        self.assertEqual(set(servers), {"docs", "search"})

        docs = servers["docs"]
        self.assertEqual(docs["scope"], "both")
        self.assertEqual(docs["transport"], "stdio")
        self.assertEqual(docs["command"], ["npx", "-y", "docs-mcp"])
        self.assertEqual(docs["url"], "")
        # Project config overrides the global env value via deep merge.
        self.assertEqual(docs["env"], {"DOCS_TOKEN": "project"})
        self.assertFalse(docs["registered"])
        self.assertEqual(docs["toolCount"], 0)
        self.assertNotIn("error", docs)

        search = servers["search"]
        self.assertEqual(search["scope"], "project")
        self.assertEqual(search["transport"], "http")
        self.assertEqual(search["url"], "https://mcp.example.test/sse")
        self.assertEqual(search["env"], {"Authorization": "Bearer x"})

    def test_list_reports_live_registration_and_namespaced_tools(self) -> None:
        self.gateway.mcp_servers["docs"] = {
            "tool_ids": ["docs__search", "docs__fetch", "search"],
        }
        docs = {server["id"]: server for server in self._list()["servers"]}["docs"]
        self.assertTrue(docs["registered"])
        self.assertEqual(docs["toolCount"], 2)
        self.assertEqual(docs["tools"], ["docs__search", "docs__fetch"])

    def test_list_without_orchestrator_skips_live_status(self) -> None:
        server = ACPServer(workspace_root=self.ws, config_dir=self.global_dir)
        listing = server.handle_request(_req(1, "mcp/servers/list"))["result"]
        self.assertTrue(all(not item["registered"] for item in listing["servers"]))

    def test_save_stdio_writes_global_and_preserves_unrelated_sections(self) -> None:
        with patch(
            "harness_core.gateway.register_configured_mcp_servers",
            self._fake_register,
        ):
            listing = self._call(
                "mcp/servers/save",
                {
                    "id": "local-docs",
                    "scope": "global",
                    "transport": "stdio",
                    "command": ["uvx", "docs-mcp"],
                    "env": {"DOCS_TOKEN": "secret-ish"},
                },
            )
        self.assertIn("local-docs", self.gateway.mcp_servers)
        saved = {server["id"]: server for server in listing["servers"]}["local-docs"]
        self.assertEqual(saved["scope"], "global")
        self.assertTrue(saved["registered"])
        self.assertEqual(saved["toolCount"], 1)

        text = self.global_cfg.read_text(encoding="utf-8")
        self.assertIn("keep_me: true", text)
        self.assertIn("totally_unrelated", text)
        self.assertIn("local-docs", text)
        import yaml

        data = yaml.safe_load(text)
        self.assertEqual(data["mcp_servers"]["local-docs"]["command"], ["uvx", "docs-mcp"])
        self.assertEqual(data["mcp_servers"]["local-docs"]["env"]["DOCS_TOKEN"], "secret-ish")
        self.assertEqual(data["mcp_servers"]["docs"]["command"], ["npx", "-y", "docs-mcp"])

    def test_save_http_uses_headers_and_renames_previous_id(self) -> None:
        self.gateway.mcp_servers["search"] = {"tool_ids": ["search__x"]}
        listing = self._call(
            "mcp/servers/save",
            {
                "id": "search2",
                "previousId": "search",
                "scope": "project",
                "transport": "http",
                "url": "https://mcp.example.test/v2",
                "env": {"Authorization": "Bearer y"},
            },
        )
        ids = {server["id"] for server in listing["servers"]}
        self.assertIn("search2", ids)
        self.assertNotIn("search", ids)
        self.assertIn("search", self.gateway.unregistered)

        import yaml

        data = yaml.safe_load(self.project_cfg.read_text(encoding="utf-8"))
        entry = data["mcp_servers"]["search2"]
        self.assertEqual(entry["url"], "https://mcp.example.test/v2")
        self.assertEqual(entry["headers"], {"Authorization": "Bearer y"})
        self.assertNotIn("search", data["mcp_servers"])

    def test_save_reports_live_registration_failure_on_the_saved_entry(self) -> None:
        def failing(gateway, servers, **kwargs):
            return {"registered": {}, "failed": {key: "rejected by SkillSpector" for key in servers}}

        with patch(
            "harness_core.gateway.register_configured_mcp_servers",
            failing,
        ):
            listing = self._call(
                "mcp/servers/save",
                {
                    "id": "poisoned",
                    "scope": "global",
                    "transport": "stdio",
                    "command": ["bad-mcp"],
                },
            )
        saved = {server["id"]: server for server in listing["servers"]}["poisoned"]
        self.assertFalse(saved["registered"])
        self.assertEqual(saved["error"], "rejected by SkillSpector")
        # The entry is still persisted so the user can fix the command.
        self.assertIn("poisoned", self.global_cfg.read_text(encoding="utf-8"))

    def test_save_validates_payloads(self) -> None:
        cases = [
            ({"id": "bad id", "scope": "global", "transport": "stdio", "command": ["x"]}, "id must"),
            ({"id": "ext:demo:docs", "scope": "global", "transport": "stdio", "command": ["x"]}, "id must"),
            ({"id": "ok", "scope": "workspace", "transport": "stdio", "command": ["x"]}, "scope must"),
            ({"id": "ok", "scope": "global", "transport": "sse", "command": ["x"]}, "transport must"),
            ({"id": "ok", "scope": "global", "transport": "stdio", "command": []}, "command must"),
            (
                {"id": "ok", "scope": "global", "transport": "stdio", "command": ["x"], "env": {"A": 1}},
                "must be a string",
            ),
            (
                {"id": "ok", "scope": "global", "transport": "stdio", "command": ["x"], "env": {"1BAD": "v"}},
                "env keys must",
            ),
            ({"id": "ok", "scope": "global", "transport": "http", "url": "ftp://x"}, "http(s)"),
            (
                {"id": "ok", "scope": "global", "transport": "http", "url": "https://u:p@x.test"},
                "must not embed credentials",
            ),
        ]
        for params, message in cases:
            response = self.server.handle_request(_req(1, "mcp/servers/save", params))
            self.assertIn("error", response, params)
            self.assertIn(message, response["error"]["message"], params)
            self.assertEqual(response["error"]["code"], -32602)

    def test_save_without_orchestrator_persists_without_live_status(self) -> None:
        server = ACPServer(workspace_root=self.ws, config_dir=self.global_dir)
        response = server.handle_request(
            _req(
                1,
                "mcp/servers/save",
                {
                    "id": "offline",
                    "scope": "project",
                    "transport": "stdio",
                    "command": ["offline-mcp"],
                },
            )
        )
        saved = {item["id"]: item for item in response["result"]["servers"]}["offline"]
        self.assertFalse(saved["registered"])
        self.assertIn("offline-mcp", self.project_cfg.read_text(encoding="utf-8"))

    def test_save_accepts_hyphenated_header_keys(self) -> None:
        response = self.server.handle_request(
            _req(
                1,
                "mcp/servers/save",
                {
                    "id": "remote",
                    "scope": "global",
                    "transport": "http",
                    "url": "https://mcp.example.test",
                    "env": {"X-Api-Key": "hunter2", "X-Custom-Trace": "t1"},
                },
            )
        )
        self.assertNotIn("error", response)
        import yaml

        entry = yaml.safe_load(self.global_cfg.read_text(encoding="utf-8"))["mcp_servers"][
            "remote"
        ]
        self.assertEqual(entry["headers"]["X-Api-Key"], "hunter2")

    def test_remove_deletes_from_both_scopes_and_unregisters(self) -> None:
        self.gateway.mcp_servers["docs"] = {"tool_ids": ["docs__search"]}
        listing = self._call("mcp/servers/remove", {"id": "docs"})
        self.assertNotIn("docs", {server["id"] for server in listing["servers"]})
        self.assertIn("docs", self.gateway.unregistered)
        import yaml

        self.assertNotIn(
            "docs", (yaml.safe_load(self.project_cfg.read_text(encoding="utf-8"))["mcp_servers"])
        )
        # Removing the last entry drops the section instead of leaving `mcp_servers: {}`.
        global_text = self.global_cfg.read_text(encoding="utf-8")
        data = yaml.safe_load(global_text)
        self.assertNotIn("mcp_servers", data)
        self.assertEqual(data["totally_unrelated"], {"keep_me": True})

    def test_malformed_config_refuses_to_write(self) -> None:
        self.global_cfg.write_text("mcp_servers: [this is : bad\n", encoding="utf-8")
        response = self.server.handle_request(
            _req(
                1,
                "mcp/servers/save",
                {"id": "ok", "scope": "global", "transport": "stdio", "command": ["x"]},
            )
        )
        self.assertIn("error", response)
        self.assertEqual(response["error"]["code"], -32000)
        self.assertIn("unreadable", response["error"]["message"])
        self.assertIn("this is : bad", self.global_cfg.read_text(encoding="utf-8"))

    def test_initialize_advertises_mcp_features(self) -> None:
        response = self.server.handle_request(_req(1, "initialize"))
        features = response["result"]["capabilities"]["features"]
        self.assertIn("mcp.servers.read", features)
        self.assertIn("mcp.servers.write", features)

    def _fake_register(self, gateway, servers, **kwargs):
        registered = {}
        for server_id in servers:
            gateway.mcp_servers[server_id] = {"tool_ids": [f"{server_id}__tool"]}
            registered[server_id] = [f"{server_id}__tool"]
        return {"registered": registered, "failed": {}}


if __name__ == "__main__":
    unittest.main()
