"""Executable plugin API (v2) for HEX extensions.

An extension with a ``plugin`` manifest section may ship a Python entry module
that defines ``register(ctx)``. The context exposes permission-gated
registration for hooks, tools, commands, providers, platforms, memory providers
and themes. :class:`PluginHost` owns loaded plugins and dispatches hooks.

Plugin code is trusted user code (same trust boundary as the rest of an
installed extension); the declared permission set is a contract, not a sandbox.
"""

from __future__ import annotations

import importlib.util
import logging
import re
import sys
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

from .manifest import PLUGIN_KINDS, ExtensionManifestError, load_manifest

logger = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class PluginKind(str, Enum):
    """Contribution kinds a plugin can declare."""

    HOOK = "hook"
    TOOL = "tool"
    COMMAND = "command"
    PROVIDER = "provider"
    PLATFORM = "platform"
    MEMORY = "memory"
    THEME = "theme"
    BROWSER = "browser"
    CONTEXT_ENGINE = "context-engine"
    IMAGE_GENERATION = "image-generation"
    VIDEO_GENERATION = "video-generation"
    DELEGATION = "delegation"
    CRON = "cron"


KIND_PERMISSIONS: dict[PluginKind, str] = {kind: PLUGIN_KINDS[kind.value] for kind in PluginKind}

SUPPORTED_HOOKS = frozenset(
    {
        "session_start",
        "session_end",
        "pre_tool_call",
        "post_tool_call",
        "pre_prompt",
        "post_response",
    }
)


class PluginError(RuntimeError):
    """Base error for plugin loading and registration."""


class PluginPermissionError(PluginError, PermissionError):
    """A plugin tried to register something it did not declare."""


class PluginRegistrationError(PluginError, ValueError):
    """A plugin registration is invalid or duplicated."""


HookCallback = Callable[[dict[str, Any]], Any]
ToolHandler = Callable[..., Any]
CommandHandler = Callable[[list[str]], Any]


@dataclass(frozen=True)
class HookSubscription:
    hook: str
    callback: HookCallback
    priority: int = 100


@dataclass(frozen=True)
class PluginTool:
    name: str
    description: str
    handler: ToolHandler
    schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class PluginCommand:
    name: str
    handler: CommandHandler
    help_text: str = ""


@dataclass
class PluginContributions:
    """Everything one plugin registered."""

    hooks: list[HookSubscription] = field(default_factory=list)
    tools: dict[str, PluginTool] = field(default_factory=dict)
    commands: dict[str, PluginCommand] = field(default_factory=dict)
    providers: dict[str, Any] = field(default_factory=dict)
    platforms: dict[str, Callable[..., Any]] = field(default_factory=dict)
    memory_providers: dict[str, Callable[..., Any]] = field(default_factory=dict)
    themes: dict[str, dict[str, Any]] = field(default_factory=dict)
    browsers: dict[str, Callable[..., Any]] = field(default_factory=dict)
    context_engines: dict[str, Callable[..., Any]] = field(default_factory=dict)
    image_generators: dict[str, Callable[..., Any]] = field(default_factory=dict)
    video_generators: dict[str, Callable[..., Any]] = field(default_factory=dict)
    delegators: dict[str, Callable[..., Any]] = field(default_factory=dict)
    cron_providers: dict[str, Callable[..., Any]] = field(default_factory=dict)

    def summary(self) -> dict[str, int]:
        return {
            "hooks": len(self.hooks),
            "tools": len(self.tools),
            "commands": len(self.commands),
            "providers": len(self.providers),
            "platforms": len(self.platforms),
            "memory": len(self.memory_providers),
            "themes": len(self.themes),
            "browsers": len(self.browsers),
            "context_engines": len(self.context_engines),
            "image_generators": len(self.image_generators),
            "video_generators": len(self.video_generators),
            "delegators": len(self.delegators),
            "cron_providers": len(self.cron_providers),
        }


@dataclass
class PluginRecord:
    plugin_id: str
    version: str
    kinds: tuple[str, ...]
    permissions: frozenset[str]
    contributions: PluginContributions
    root: Path | None = None
    enabled: bool = True


def _checked_name(name: Any, what: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name.strip()):
        raise PluginRegistrationError(f"{what} names must be lowercase identifiers (max 64 chars).")
    return name.strip()


class PluginContext:
    """Typed, permission-gated registration surface passed to ``register(ctx)``."""

    def __init__(
        self,
        plugin_id: str,
        permissions: Iterable[str],
        contributions: PluginContributions,
        *,
        hex_home: Path | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self.permissions = frozenset(permissions)
        self.hex_home = hex_home
        self.logger = logging.getLogger(f"hex.plugin.{plugin_id}")
        self._contributions = contributions

    def _require(self, kind: PluginKind) -> None:
        permission = KIND_PERMISSIONS[kind]
        if permission not in self.permissions:
            raise PluginPermissionError(
                f"plugin '{self.plugin_id}' did not declare '{permission}' for kind '{kind.value}'"
            )

    def _namespaced(self, name: Any, what: str) -> str:
        return f"plugin:{self.plugin_id}:{_checked_name(name, what)}"

    def subscribe_hook(self, hook: str, callback: HookCallback, priority: int = 100) -> None:
        """Subscribe a callback to a supported hook (kind: hook)."""
        self._require(PluginKind.HOOK)
        if hook not in SUPPORTED_HOOKS:
            raise PluginRegistrationError(
                f"unknown hook '{hook}'; supported: {', '.join(sorted(SUPPORTED_HOOKS))}"
            )
        if not callable(callback):
            raise PluginRegistrationError("hook callback must be callable")
        self._contributions.hooks.append(HookSubscription(hook, callback, int(priority)))

    def register_tool(
        self,
        name: str,
        description: str,
        handler: ToolHandler,
        schema: dict[str, Any] | None = None,
    ) -> str:
        """Register a namespaced tool (kind: tool). Returns the full tool name."""
        self._require(PluginKind.TOOL)
        key = self._namespaced(name, "tool")
        if key in self._contributions.tools:
            raise PluginRegistrationError(f"tool '{key}' is already registered")
        if not callable(handler):
            raise PluginRegistrationError("tool handler must be callable")
        self._contributions.tools[key] = PluginTool(key, str(description)[:500], handler, schema)
        return key

    def register_command(self, name: str, handler: CommandHandler, help_text: str = "") -> str:
        """Register a namespaced slash command (kind: command). Returns the full name."""
        self._require(PluginKind.COMMAND)
        key = self._namespaced(name, "command")
        if key in self._contributions.commands:
            raise PluginRegistrationError(f"command '{key}' is already registered")
        if not callable(handler):
            raise PluginRegistrationError("command handler must be callable")
        self._contributions.commands[key] = PluginCommand(key, handler, str(help_text)[:200])
        return key

    def register_provider(self, profile: Any, name: str | None = None) -> str:
        """Register a ProviderProfile (kind: provider)."""
        self._require(PluginKind.PROVIDER)
        from harness_core.providers.profile import ProviderProfile

        if not isinstance(profile, ProviderProfile):
            raise PluginRegistrationError("register_provider expects a ProviderProfile")
        key = self._namespaced(name or profile.spec.id, "provider")
        if key in self._contributions.providers:
            raise PluginRegistrationError(f"provider '{key}' is already registered")
        self._contributions.providers[key] = profile
        return key

    def register_platform(self, name: str, factory: Callable[..., Any]) -> str:
        """Register a messaging platform adapter factory (kind: platform)."""
        self._require(PluginKind.PLATFORM)
        key = self._namespaced(name, "platform")
        if key in self._contributions.platforms:
            raise PluginRegistrationError(f"platform '{key}' is already registered")
        if not callable(factory):
            raise PluginRegistrationError("platform factory must be callable")
        self._contributions.platforms[key] = factory
        return key

    def register_memory_provider(self, name: str, factory: Callable[..., Any]) -> str:
        """Register a memory provider factory (kind: memory)."""
        self._require(PluginKind.MEMORY)
        key = self._namespaced(name, "memory provider")
        if key in self._contributions.memory_providers:
            raise PluginRegistrationError(f"memory provider '{key}' is already registered")
        if not callable(factory):
            raise PluginRegistrationError("memory provider factory must be callable")
        self._contributions.memory_providers[key] = factory
        return key

    def register_theme(self, theme: dict[str, Any]) -> str:
        """Register a declarative theme (kind: theme)."""
        self._require(PluginKind.THEME)
        if not isinstance(theme, dict):
            raise PluginRegistrationError("theme must be an object")
        theme_id = _checked_name(theme.get("id"), "theme")
        if theme_id in self._contributions.themes:
            raise PluginRegistrationError(f"theme '{theme_id}' is already registered")
        self._contributions.themes[theme_id] = dict(theme)
        return theme_id

    def _register(self, kind: PluginKind, bucket: dict[str, Any], name: Any, value: Any, what: str) -> str:
        """Shared registration path for the extended kinds."""
        self._require(kind)
        key = self._namespaced(name, what)
        if key in bucket:
            raise PluginRegistrationError(f"{what} '{key}' is already registered")
        if not callable(value):
            raise PluginRegistrationError(f"{what} must be callable")
        bucket[key] = value
        return key

    def register_browser(self, name: str, factory: Callable[..., Any]) -> str:
        """Register a browser backend factory (kind: browser)."""
        return self._register(PluginKind.BROWSER, self._contributions.browsers, name, factory, "browser")

    def register_context_engine(self, name: str, engine: Callable[..., Any]) -> str:
        """Register a context assembly engine (kind: context-engine)."""
        return self._register(
            PluginKind.CONTEXT_ENGINE, self._contributions.context_engines, name, engine, "context engine"
        )

    def register_image_generator(self, name: str, generator: Callable[..., Any]) -> str:
        """Register an image generator (kind: image-generation)."""
        return self._register(
            PluginKind.IMAGE_GENERATION, self._contributions.image_generators, name, generator, "image generator"
        )

    def register_video_generator(self, name: str, generator: Callable[..., Any]) -> str:
        """Register a video generator (kind: video-generation)."""
        return self._register(
            PluginKind.VIDEO_GENERATION, self._contributions.video_generators, name, generator, "video generator"
        )

    def register_delegator(self, name: str, factory: Callable[..., Any]) -> str:
        """Register a subagent delegator factory (kind: delegation)."""
        return self._register(PluginKind.DELEGATION, self._contributions.delegators, name, factory, "delegator")

    def register_cron_provider(self, name: str, factory: Callable[..., Any]) -> str:
        """Register a scheduled-job provider (kind: cron)."""
        return self._register(PluginKind.CRON, self._contributions.cron_providers, name, factory, "cron provider")


def _load_entry_module(root: Path, entry: str, plugin_id: str) -> Any:
    """Import the plugin entry module, confined to the extension root."""
    resolved_root = root.resolve()
    entry_path = (root / entry).resolve()
    if not entry_path.is_file() or not entry_path.is_relative_to(resolved_root):
        raise PluginError(f"plugin entry not found inside the extension: {entry}")
    module_name = "hex_plugin_" + re.sub(r"[^a-zA-Z0-9_]", "_", plugin_id)
    spec = importlib.util.spec_from_file_location(module_name, entry_path)
    if spec is None or spec.loader is None:
        raise PluginError(f"cannot create an import spec for plugin entry {entry}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


class PluginHost:
    """Owns loaded plugins and exposes their enabled contributions."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._plugins: dict[str, PluginRecord] = {}
        self._isolated: dict[str, Any] = {}

    def load(self, root: Path | str, *, enabled: bool = True, hex_home: Path | None = None) -> PluginRecord:
        """Validate an extension, import its entry module and call ``register(ctx)``."""
        root_path = Path(root)
        manifest = load_manifest(root_path)
        section = manifest.get("plugin")
        if not section:
            raise PluginError(f"extension at {root_path} has no plugin section")
        plugin_id = manifest["id"]
        with self._lock:
            if plugin_id in self._plugins:
                raise PluginRegistrationError(f"plugin '{plugin_id}' is already loaded")
        if section.get("isolation") == "subprocess":
            return self._load_isolated(plugin_id, root_path, manifest, enabled=enabled)
        contributions = PluginContributions()
        context = PluginContext(plugin_id, manifest["permissions"], contributions, hex_home=hex_home)
        module = _load_entry_module(root_path, section["entry"], plugin_id)
        register = getattr(module, "register", None)
        if not callable(register):
            raise PluginError(f"plugin entry for '{plugin_id}' must define register(ctx)")
        register(context)
        record = PluginRecord(
            plugin_id=plugin_id,
            version=manifest["version"],
            kinds=tuple(section["kinds"]),
            permissions=frozenset(manifest["permissions"]),
            contributions=contributions,
            root=root_path,
            enabled=enabled,
        )
        with self._lock:
            self._plugins[plugin_id] = record
        return record

    @staticmethod
    def _isolated_proxy(process: Any, key: str) -> Callable[..., Any]:
        def proxy(*args: Any, **kwargs: Any) -> Any:
            return process.invoke(key, args, kwargs)

        return proxy

    def _load_isolated(
        self,
        plugin_id: str,
        root: Path,
        manifest: dict[str, Any],
        *,
        enabled: bool,
    ) -> PluginRecord:
        """Load a plugin through the subprocess runner and proxy its callables."""
        from .plugin_isolation import IsolatedPluginProcess

        process = IsolatedPluginProcess(plugin_id, root)
        try:
            registrations = process.start()
        except Exception:
            process.close()
            raise
        contributions = PluginContributions()
        for message in registrations:
            kind = message.get("kind")
            key = str(message.get("key") or "")
            if kind == "hook":
                contributions.hooks.append(
                    HookSubscription(
                        str(message.get("hook") or ""),
                        self._isolated_proxy(process, key),
                        int(message.get("priority", 100)),
                    )
                )
            elif kind == "tool":
                name = f"plugin:{plugin_id}:{message.get('name')}"
                contributions.tools[name] = PluginTool(
                    name,
                    str(message.get("description", "")),
                    self._isolated_proxy(process, key),
                    message.get("schema"),
                )
            elif kind == "command":
                name = f"plugin:{plugin_id}:{message.get('name')}"
                contributions.commands[name] = PluginCommand(
                    name,
                    self._isolated_proxy(process, key),
                    str(message.get("help", "")),
                )
            elif kind == "theme":
                theme = message.get("theme")
                if isinstance(theme, dict) and theme.get("id"):
                    contributions.themes[str(theme["id"])] = theme
        record = PluginRecord(
            plugin_id=plugin_id,
            version=manifest["version"],
            kinds=tuple(manifest["plugin"]["kinds"]),
            permissions=frozenset(manifest["permissions"]),
            contributions=contributions,
            root=root,
            enabled=enabled,
        )
        with self._lock:
            self._plugins[plugin_id] = record
            self._isolated[plugin_id] = process
        return record

    def _record(self, plugin_id: str) -> PluginRecord:
        with self._lock:
            record = self._plugins.get(plugin_id)
        if record is None:
            raise PluginError(f"plugin '{plugin_id}' is not loaded")
        return record

    def enable(self, plugin_id: str) -> None:
        self._record(plugin_id).enabled = True

    def disable(self, plugin_id: str) -> None:
        self._record(plugin_id).enabled = False

    def unload(self, plugin_id: str) -> bool:
        with self._lock:
            record = self._plugins.pop(plugin_id, None)
            process = self._isolated.pop(plugin_id, None)
        if process is not None:
            process.close()
        return record is not None

    def _enabled(self) -> list[PluginRecord]:
        with self._lock:
            return [record for record in self._plugins.values() if record.enabled]

    def dispatch_hook(self, hook: str, payload: dict[str, Any] | None = None) -> list[Any]:
        """Run every enabled subscription for *hook* in priority order.

        A failing callback is logged and never stops the remaining callbacks.
        """
        if hook not in SUPPORTED_HOOKS:
            raise PluginRegistrationError(f"unknown hook '{hook}'")
        subscriptions: list[tuple[int, str, HookCallback]] = []
        for record in self._enabled():
            for subscription in record.contributions.hooks:
                if subscription.hook == hook:
                    subscriptions.append((subscription.priority, record.plugin_id, subscription.callback))
        subscriptions.sort(key=lambda item: (item[0], item[1]))
        results: list[Any] = []
        for _, plugin_id, callback in subscriptions:
            try:
                results.append(callback(dict(payload or {})))
            except Exception as exc:  # one bad hook must not break the turn
                logger.warning("plugin '%s' hook '%s' failed: %s", plugin_id, hook, exc)
        return results

    def _merged(self, attribute: str) -> dict[str, Any]:
        """Merge one contribution bucket across every enabled plugin."""
        merged: dict[str, Any] = {}
        for record in self._enabled():
            merged.update(getattr(record.contributions, attribute))
        return merged

    def tools(self) -> dict[str, PluginTool]:
        return self._merged("tools")

    def commands(self) -> dict[str, PluginCommand]:
        return self._merged("commands")

    def providers(self) -> dict[str, Any]:
        return self._merged("providers")

    def platforms(self) -> dict[str, Callable[..., Any]]:
        return self._merged("platforms")

    def memory_providers(self) -> dict[str, Callable[..., Any]]:
        return self._merged("memory_providers")

    def themes(self) -> dict[str, dict[str, Any]]:
        return self._merged("themes")

    def browsers(self) -> dict[str, Callable[..., Any]]:
        return self._merged("browsers")

    def context_engines(self) -> dict[str, Callable[..., Any]]:
        return self._merged("context_engines")

    def image_generators(self) -> dict[str, Callable[..., Any]]:
        return self._merged("image_generators")

    def video_generators(self) -> dict[str, Callable[..., Any]]:
        return self._merged("video_generators")

    def delegators(self) -> dict[str, Callable[..., Any]]:
        return self._merged("delegators")

    def cron_providers(self) -> dict[str, Callable[..., Any]]:
        return self._merged("cron_providers")

    def invoke_tool(self, name: str, *args: Any, **kwargs: Any) -> Any:
        tool = self.tools().get(name)
        if tool is None:
            raise PluginError(f"plugin tool '{name}' is not registered or is disabled")
        return tool.handler(*args, **kwargs)

    def invoke_command(self, name: str, args: list[str] | None = None) -> Any:
        command = self.commands().get(name)
        if command is None:
            raise PluginError(f"plugin command '{name}' is not registered or is disabled")
        return command.handler(list(args or []))

    def list_plugins(self) -> list[dict[str, Any]]:
        with self._lock:
            records = list(self._plugins.values())
            isolated = set(self._isolated)
        return [
            {
                "id": record.plugin_id,
                "version": record.version,
                "kinds": list(record.kinds),
                "permissions": sorted(record.permissions),
                "enabled": record.enabled,
                "isolation": "subprocess" if record.plugin_id in isolated else "in_process",
                "contributions": record.contributions.summary(),
            }
            for record in records
        ]
