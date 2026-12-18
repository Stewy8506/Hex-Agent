"""Subprocess plugin runner for isolated plugin execution.

Started by the host as ``python -m harness_core.extensions.plugin_runner <root>``.
It loads the plugin, serializes its registrations to stdout as JSON lines, and
serves callable invocations until it receives a shutdown message.

Only kinds that can cross a process boundary as metadata are supported here:
``hook``, ``tool``, ``command`` (callables served by RPC) and ``theme``
(declarative). Everything else must run in-process.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable

from .manifest import load_manifest
from .plugin_api import SUPPORTED_HOOKS, PluginRegistrationError, _checked_name, _load_entry_module


class RunnerContext:
    """The subset of the plugin context that survives process isolation."""

    def __init__(self) -> None:
        self.handlers: dict[str, Callable[..., Any]] = {}
        self._sequence = 0

    @staticmethod
    def emit(payload: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()

    def _key(self, kind: str, name: str) -> str:
        self._sequence += 1
        return f"{kind}:{name}:{self._sequence}"

    @staticmethod
    def _unsupported(kind: str) -> None:
        raise PluginRegistrationError(
            f"plugin kind '{kind}' is not supported in subprocess isolation; run the plugin in-process"
        )

    def subscribe_hook(self, hook: str, callback: Any, priority: int = 100) -> None:
        if hook not in SUPPORTED_HOOKS:
            raise PluginRegistrationError(f"unknown hook '{hook}'")
        key = self._key("hook", hook)
        self.handlers[key] = callback
        self.emit({"type": "register", "kind": "hook", "key": key, "hook": hook, "priority": int(priority)})

    def register_tool(self, name: str, description: str, handler: Any, schema: dict | None = None) -> str:
        clean = _checked_name(name, "tool")
        key = self._key("tool", clean)
        self.handlers[key] = handler
        self.emit(
            {
                "type": "register",
                "kind": "tool",
                "key": key,
                "name": clean,
                "description": str(description)[:500],
                "schema": schema,
            }
        )
        return key

    def register_command(self, name: str, handler: Any, help_text: str = "") -> str:
        clean = _checked_name(name, "command")
        key = self._key("command", clean)
        self.handlers[key] = handler
        self.emit(
            {
                "type": "register",
                "kind": "command",
                "key": key,
                "name": clean,
                "help": str(help_text)[:200],
            }
        )
        return key

    def register_theme(self, theme: dict[str, Any]) -> str:
        if not isinstance(theme, dict) or not theme.get("id"):
            raise PluginRegistrationError("theme must be an object with an id")
        self.emit({"type": "register", "kind": "theme", "theme": dict(theme)})
        return str(theme["id"])

    # Kinds that cannot cross the process boundary.
    def register_provider(self, profile: Any, name: str | None = None) -> str:
        self._unsupported("provider")

    def register_platform(self, name: str, factory: Any) -> str:
        self._unsupported("platform")

    def register_memory_provider(self, name: str, factory: Any) -> str:
        self._unsupported("memory")

    def register_browser(self, name: str, factory: Any) -> str:
        self._unsupported("browser")

    def register_context_engine(self, name: str, engine: Any) -> str:
        self._unsupported("context-engine")

    def register_image_generator(self, name: str, generator: Any) -> str:
        self._unsupported("image-generation")

    def register_video_generator(self, name: str, generator: Any) -> str:
        self._unsupported("video-generation")

    def register_delegator(self, name: str, factory: Any) -> str:
        self._unsupported("delegation")

    def register_cron_provider(self, name: str, factory: Any) -> str:
        self._unsupported("cron")

    def invoke(self, key: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        handler = self.handlers.get(key)
        if handler is None:
            raise KeyError(f"unknown handler {key}")
        return handler(*args, **kwargs)


def main(argv: list[str] | None = None) -> int:
    """Run the plugin and serve invocations until shutdown."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: plugin_runner <extension-root>", file=sys.stderr)
        return 2
    root = Path(args[0])
    try:
        manifest = load_manifest(root)
    except Exception as exc:  # the host reports this as a failed load
        print(f"invalid extension: {exc}", file=sys.stderr)
        return 2
    section = manifest.get("plugin")
    if not section:
        print("extension is not a plugin", file=sys.stderr)
        return 2
    module = _load_entry_module(root, section["entry"], manifest["id"])
    register = getattr(module, "register", None)
    if not callable(register):
        print("plugin entry must define register(ctx)", file=sys.stderr)
        return 2
    context = RunnerContext()
    try:
        register(context)
    except Exception as exc:  # report to the host instead of dying silently
        context.emit({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        return 2
    context.emit({"type": "ready", "pluginId": manifest["id"]})

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("type") == "shutdown":
            return 0
        if message.get("type") != "invoke":
            continue
        key = str(message.get("id") or "")
        request_id = message.get("requestId")
        try:
            value = context.invoke(key, list(message.get("args") or []), dict(message.get("kwargs") or {}))
            response: dict[str, Any] = {"type": "result", "requestId": request_id, "ok": True, "value": value}
        except Exception as exc:  # a handler failure is reported, never fatal
            response = {
                "type": "result",
                "requestId": request_id,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        try:
            line_out = json.dumps(response, default=str)
        except (TypeError, ValueError) as exc:
            line_out = json.dumps(
                {"type": "result", "requestId": request_id, "ok": False, "error": f"unserializable result: {exc}"}
            )
        sys.stdout.write(line_out + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
