"""Behaviour tests for plugin API v2: manifest section, context and host."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness_core.extensions.manifest import ExtensionManifestError, load_manifest
from harness_core.extensions.plugin_api import (
    PluginContext,
    PluginContributions,
    PluginError,
    PluginHost,
    PluginPermissionError,
    PluginRegistrationError,
)

EXAMPLE_PLUGIN = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "development"
    / "hermes-parity"
    / "examples"
    / "plugin-demo"
)

PLUGIN_SOURCE = """\
def register(ctx):
    ctx.subscribe_hook("pre_tool_call", lambda payload: ("first", payload.get("tool")), priority=20)
    ctx.subscribe_hook("pre_tool_call", lambda payload: "second", priority=10)
    ctx.register_tool("echo", "Echo text", lambda text: text)
    ctx.register_command("hello", lambda args: "hello " + " ".join(args))
    ctx.register_theme({"id": "demo-theme", "name": "Demo"})
"""


def _write_manifest(
    root: Path,
    *,
    permissions: list[str],
    kinds: list[str],
    plugin_extra: dict | None = None,
    source: str = PLUGIN_SOURCE,
    entry: str = "plugin.py",
    write_source: bool = True,
) -> Path:
    plugin = {"apiVersion": 2, "entry": entry, "kinds": kinds}
    plugin.update(plugin_extra or {})
    manifest = {
        "id": "demo",
        "name": "Demo Plugin",
        "version": "1.0.0",
        "permissions": permissions,
        "plugin": plugin,
    }
    (root / "hex-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
    if write_source:
        (root / entry).parent.mkdir(parents=True, exist_ok=True)
        (root / entry).write_text(source, encoding="utf-8")
    return root


# --- manifest v2 -----------------------------------------------------------


def test_valid_plugin_section_is_normalized(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe", "tools:register"], kinds=["tool", "hook"])
    manifest = load_manifest(tmp_path)
    assert manifest["plugin"] == {"apiVersion": 2, "entry": "plugin.py", "kinds": ["hook", "tool"]}


def test_kind_requires_its_permission(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["tool"])
    with pytest.raises(ExtensionManifestError, match="tools:register"):
        load_manifest(tmp_path)


def test_unsupported_kind_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["telepathy"])
    with pytest.raises(ExtensionManifestError, match="Unsupported plugin kinds"):
        load_manifest(tmp_path)


def test_bad_api_version_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], plugin_extra={"apiVersion": 1})
    with pytest.raises(ExtensionManifestError, match="apiVersion"):
        load_manifest(tmp_path)


def test_entry_traversal_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], entry="../evil.py")
    with pytest.raises(ExtensionManifestError, match="relative .py path"):
        load_manifest(tmp_path)


def test_entry_must_be_python(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], entry="plugin.sh")
    with pytest.raises(ExtensionManifestError, match="relative .py path"):
        load_manifest(tmp_path)


def test_unknown_plugin_field_rejected(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], plugin_extra={"sandbox": True})
    with pytest.raises(ExtensionManifestError, match="unsupported fields"):
        load_manifest(tmp_path)


def test_v1_manifest_still_loads(tmp_path: Path) -> None:
    manifest = {
        "id": "legacy",
        "name": "Legacy",
        "version": "1.0.0",
        "permissions": ["theme"],
        "themes": [{"id": "legacy-dark", "name": "Legacy", "colors": {"accent": "#112233"}}],
    }
    (tmp_path / "hex-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
    loaded = load_manifest(tmp_path)
    assert "plugin" not in loaded
    assert loaded["themes"][0]["id"] == "legacy-dark"


# --- plugin context --------------------------------------------------------


def test_context_enforces_permissions() -> None:
    contributions = PluginContributions()
    context = PluginContext("p", [], contributions)
    with pytest.raises(PluginPermissionError):
        context.register_tool("echo", "Echo", lambda: None)
    with pytest.raises(PluginPermissionError):
        context.subscribe_hook("session_start", lambda payload: None)


def test_context_namespaces_and_rejects_duplicates() -> None:
    context = PluginContext("p", ["tools:register"], PluginContributions())
    name = context.register_tool("echo", "Echo", lambda: "ok")
    assert name == "plugin:p:echo"
    with pytest.raises(PluginRegistrationError):
        context.register_tool("echo", "Echo again", lambda: "ok")


def test_context_rejects_unknown_hook() -> None:
    context = PluginContext("p", ["hooks:subscribe"], PluginContributions())
    with pytest.raises(PluginRegistrationError, match="unknown hook"):
        context.subscribe_hook("not_a_hook", lambda payload: None)


# --- plugin host -----------------------------------------------------------


def _host_plugin(tmp_path: Path) -> Path:
    return _write_manifest(
        tmp_path,
        permissions=["hooks:subscribe", "tools:register", "commands:register", "theme"],
        kinds=["hook", "tool", "command", "theme"],
    )


def test_host_loads_contributions_and_dispatches_in_priority_order(tmp_path: Path) -> None:
    host = PluginHost()
    record = host.load(_host_plugin(tmp_path))
    assert record.kinds == ("command", "hook", "theme", "tool")
    assert host.dispatch_hook("pre_tool_call", {"tool": "read_file"}) == ["second", ("first", "read_file")]
    assert host.invoke_tool("plugin:demo:echo", text="hi") == "hi"
    assert host.invoke_command("plugin:demo:hello", ["world"]) == "hello world"
    assert "demo-theme" in host.themes()


def test_disable_removes_contributions_and_enable_restores(tmp_path: Path) -> None:
    host = PluginHost()
    host.load(_host_plugin(tmp_path))
    host.disable("demo")
    assert host.tools() == {}
    assert host.dispatch_hook("pre_tool_call", {}) == []
    assert host.themes() == {}
    host.enable("demo")
    assert host.tools()


def test_unload_is_idempotent(tmp_path: Path) -> None:
    host = PluginHost()
    host.load(_host_plugin(tmp_path))
    assert host.unload("demo") is True
    assert host.unload("demo") is False
    assert host.list_plugins() == []


def test_duplicate_load_rejected(tmp_path: Path) -> None:
    host = PluginHost()
    root = _host_plugin(tmp_path)
    host.load(root)
    with pytest.raises(PluginRegistrationError, match="already loaded"):
        host.load(root)


def test_hook_failure_is_isolated(tmp_path: Path) -> None:
    source = """\
def register(ctx):
    ctx.subscribe_hook("session_start", lambda payload: (_ for _ in ()).throw(RuntimeError("boom")), priority=1)
    ctx.subscribe_hook("session_start", lambda payload: "ok", priority=2)
"""
    host = PluginHost()
    host.load(_write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], source=source))
    assert host.dispatch_hook("session_start", {}) == ["ok"]


def test_plugin_without_register_rejected(tmp_path: Path) -> None:
    host = PluginHost()
    root = _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], source="x = 1\n")
    with pytest.raises(PluginError, match="register"):
        host.load(root)


def test_missing_entry_rejected(tmp_path: Path) -> None:
    host = PluginHost()
    root = _write_manifest(
        tmp_path, permissions=["hooks:subscribe"], kinds=["hook"], entry="missing.py", write_source=False
    )
    with pytest.raises(PluginError, match="entry not found"):
        host.load(root)


def test_example_plugin_exercises_every_kind() -> None:
    host = PluginHost()
    record = host.load(EXAMPLE_PLUGIN)
    summary = record.contributions.summary()
    assert all(count >= 1 for count in summary.values()), summary
    assert host.dispatch_hook("session_start", {"x": 1})[0]["plugin"] == "plugin-demo"


def test_extended_kind_requires_its_permission(tmp_path: Path) -> None:
    _write_manifest(tmp_path, permissions=["hooks:subscribe"], kinds=["browser"])
    with pytest.raises(ExtensionManifestError, match="browser:register"):
        load_manifest(tmp_path)


def test_host_exposes_extended_contributions() -> None:
    host = PluginHost()
    host.load(EXAMPLE_PLUGIN)
    assert host.browsers()
    assert host.context_engines()
    assert host.image_generators()
    assert host.video_generators()
    assert host.delegators()
    assert host.cron_providers()


def test_extended_kind_registration_rejects_non_callables() -> None:
    context = PluginContext("p", ["browser:register"], PluginContributions())
    with pytest.raises(PluginRegistrationError):
        context.register_browser("demo", "not-callable")


def test_extended_kind_registration_rejects_duplicates() -> None:
    context = PluginContext("p", ["cron:register"], PluginContributions())
    context.register_cron_provider("demo", lambda: [])
    with pytest.raises(PluginRegistrationError):
        context.register_cron_provider("demo", lambda: [])


def test_host_rejects_unknown_plugins_and_contributions() -> None:
    host = PluginHost()
    with pytest.raises(PluginError):
        host.enable("missing")
    with pytest.raises(PluginError):
        host.disable("missing")
    with pytest.raises(PluginError):
        host.invoke_tool("plugin:x:none")
    with pytest.raises(PluginError):
        host.invoke_command("plugin:x:none")
