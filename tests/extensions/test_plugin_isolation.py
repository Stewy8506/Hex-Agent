"""Tests for host-process plugin isolation (subprocess runner + proxies)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness_core.extensions.manifest import ExtensionManifestError, load_manifest
from harness_core.extensions.plugin_api import PluginError, PluginHost

_ISOLATED_SOURCE = """
def register(ctx):
    ctx.subscribe_hook("session_start", lambda payload: {"doubled": payload.get("n", 0) * 2})
    ctx.register_tool("double", "Double a number", lambda n: n * 2)
    ctx.register_command("greet", lambda args: "hi " + " ".join(args))
    ctx.register_theme({"id": "iso-theme", "name": "Iso"})
"""

_RAISING_SOURCE = """
def register(ctx):
    ctx.register_tool("explode", "Always fails", lambda: (_ for _ in ()).throw(ValueError("boom")))
    ctx.register_tool("sleepy", "Sleeps", lambda: __import__("time").sleep(2) or "late")
"""

_UNSUPPORTED_SOURCE = """
def register(ctx):
    ctx.register_platform("demo", lambda **kwargs: None)
"""

_PERMISSIONS = {
    "hook": "hooks:subscribe",
    "tool": "tools:register",
    "command": "commands:register",
    "theme": "theme",
    "platform": "platforms:register",
}


def _write_plugin(
    root: Path,
    source: str,
    *,
    kinds: tuple[str, ...] = ("hook", "tool", "command", "theme"),
    isolation: str | None = "subprocess",
) -> Path:
    plugin: dict = {"apiVersion": 2, "entry": "plugin.py", "kinds": list(kinds)}
    if isolation is not None:
        plugin["isolation"] = isolation
    manifest = {
        "id": "iso",
        "name": "Isolated Plugin",
        "version": "1.0.0",
        "permissions": [_PERMISSIONS[kind] for kind in kinds],
        "plugin": plugin,
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "hex-extension.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "plugin.py").write_text(source, encoding="utf-8")
    return root


def test_isolated_plugin_registers_invokes_and_unloads(tmp_path: Path) -> None:
    host = PluginHost()
    host.load(_write_plugin(tmp_path / "plugin", _ISOLATED_SOURCE))
    assert host.list_plugins()[0]["isolation"] == "subprocess"
    assert host.invoke_tool("plugin:iso:double", 21) == 42
    assert host.invoke_command("plugin:iso:greet", ["there"]) == "hi there"
    assert host.dispatch_hook("session_start", {"n": 3}) == [{"doubled": 6}]
    assert "iso-theme" in host.themes()
    assert host.unload("iso") is True
    assert host.list_plugins() == []


def test_in_process_remains_the_default(tmp_path: Path) -> None:
    host = PluginHost()
    host.load(_write_plugin(tmp_path / "plugin", _ISOLATED_SOURCE, isolation=None))
    assert host.list_plugins()[0]["isolation"] == "in_process"


def test_unadvertised_kind_is_rejected_cleanly(tmp_path: Path) -> None:
    host = PluginHost()
    with pytest.raises(PluginError, match="platform"):
        host.load(_write_plugin(tmp_path / "plugin", _UNSUPPORTED_SOURCE, kinds=("platform",)))


def test_handler_error_and_timeout(tmp_path: Path) -> None:
    host = PluginHost()
    host.load(_write_plugin(tmp_path / "plugin", _RAISING_SOURCE, kinds=("tool",)))
    with pytest.raises(PluginError, match="ValueError: boom"):
        host.invoke_tool("plugin:iso:explode")
    host._isolated["iso"].timeout = 0.2
    with pytest.raises(TimeoutError):
        host.invoke_tool("plugin:iso:sleepy")
    assert host.unload("iso") is True


def test_manifest_validates_isolation(tmp_path: Path) -> None:
    root = _write_plugin(tmp_path / "plugin", _ISOLATED_SOURCE, isolation="vm")
    with pytest.raises(ExtensionManifestError, match="isolation"):
        load_manifest(root)


def test_runner_context_rejects_unknown_hook_bad_theme_and_missing_handler() -> None:
    from harness_core.extensions.plugin_api import PluginRegistrationError
    from harness_core.extensions.plugin_runner import RunnerContext

    context = RunnerContext()
    with pytest.raises(PluginRegistrationError):
        context.subscribe_hook("not_a_hook", lambda payload: None)
    with pytest.raises(PluginRegistrationError):
        context.register_theme({"name": "missing id"})
    with pytest.raises(KeyError):
        context.invoke("hook:missing:1", [], {})
