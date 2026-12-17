"""Provider profiles: registration, override precedence and user discovery.

Built-in providers live in :mod:`harness_core.providers.registry` as
``ProviderSpec`` rows. A :class:`ProviderProfile` wraps a spec with optional
behaviour hooks (credential resolution, base URL, headers, reasoning clamps,
dynamic catalog) plus a ``source`` label, and can be registered at runtime by
user plugins under ``$HEX_HOME/providers`` or by entry points.

Precedence is explicit: ``builtin`` < ``user`` < ``entrypoint``. A duplicate
registration is rejected unless ``override=True`` is passed, and a lower
precedence source can never replace a higher one.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

if TYPE_CHECKING:
    from .registry import ProviderSpec

logger = logging.getLogger(__name__)

SOURCE_PRECEDENCE = {"builtin": 0, "user": 1, "entrypoint": 2}
ENTRY_POINT_GROUP = "hex.providers"

ApiKeyResolver = Callable[[dict[str, str] | None], "str | None"]
BaseUrlResolver = Callable[[dict[str, str] | None], str]
HeadersBuilder = Callable[[dict[str, str]], dict[str, str]]
ReasoningClamp = Callable[[str | None], "str | None"]
CatalogSource = Callable[[], tuple[tuple[str, str], ...]]


@dataclass(frozen=True)
class ProviderProfile:
    """A provider spec plus optional behaviour hooks and a source label."""

    spec: ProviderSpec
    source: str = "builtin"
    version: str = "1"
    resolve_api_key: ApiKeyResolver | None = None
    resolve_base_url: BaseUrlResolver | None = None
    build_headers: HeadersBuilder | None = None
    clamp_reasoning: ReasoningClamp | None = None
    catalog: CatalogSource | None = None

    @property
    def id(self) -> str:
        return self.spec.id

    @property
    def name(self) -> str:
        return self.spec.name

    def api_key(self, creds: dict[str, str] | None = None) -> str | None:
        """Resolve the API key through the hook when set, else the spec."""
        if self.resolve_api_key is not None:
            return self.resolve_api_key(creds)
        return self.spec.resolve_api_key(creds)

    def base_url(self, creds: dict[str, str] | None = None) -> str:
        """Resolve the base URL through the hook when set, else the spec."""
        if self.resolve_base_url is not None:
            return self.resolve_base_url(creds)
        return self.spec.resolve_base_url(creds)

    def headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Merge spec headers, caller extras and the hook (in that order)."""
        merged = dict(self.spec.extra_headers)
        merged.update(extra or {})
        if self.build_headers is not None:
            merged = self.build_headers(merged)
        return merged

    def reasoning_effort(self, effort: str | None) -> str | None:
        """Clamp a reasoning effort through the hook when set."""
        if self.clamp_reasoning is not None:
            return self.clamp_reasoning(effort)
        return effort

    def models(self) -> tuple[tuple[str, str], ...]:
        """Curated models plus any dynamic catalog entries (curated wins)."""
        merged: dict[str, str] = dict(self.spec.curated_models)
        if self.catalog is not None:
            for model_id, label in self.catalog():
                merged.setdefault(model_id, label)
        return tuple(merged.items())

    def validate(self) -> list[str]:
        """Return configuration problems found at registration time."""
        problems: list[str] = []
        if not str(self.spec.id or "").strip():
            problems.append("provider id is required")
        if self.source not in SOURCE_PRECEDENCE:
            problems.append(f"unknown source {self.source!r}")
        if self.version and not isinstance(self.version, str):
            problems.append("version must be a string")
        return problems


class ProviderProfileRegistry:
    """Thread-safe registry of provider profiles with explicit precedence."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._profiles: dict[str, ProviderProfile] = {}

    def register(self, profile: ProviderProfile, *, override: bool = False) -> ProviderProfile:
        """Register *profile*; reject duplicates unless *override* is explicit."""
        problems = profile.validate()
        if problems:
            raise ValueError(f"invalid provider profile {profile.spec.id!r}: {', '.join(problems)}")
        key = str(profile.spec.id).strip().lower()
        with self._lock:
            existing = self._profiles.get(key)
            if existing is not None:
                if not override:
                    raise ValueError(
                        f"provider {key!r} is already registered "
                        f"(source={existing.source}); pass override=True to replace it"
                    )
                if SOURCE_PRECEDENCE[profile.source] < SOURCE_PRECEDENCE[existing.source]:
                    raise ValueError(
                        f"cannot replace {existing.source} provider {key!r} with "
                        f"lower-precedence {profile.source}"
                    )
            self._profiles[key] = profile
            return profile

    def get(self, provider_id: str | None) -> ProviderProfile | None:
        if not provider_id:
            return None
        with self._lock:
            return self._profiles.get(str(provider_id).strip().lower())

    def list(self) -> list[ProviderProfile]:
        with self._lock:
            return list(self._profiles.values())

    def ids(self) -> list[str]:
        with self._lock:
            return list(self._profiles)

    def unregister(self, provider_id: str) -> bool:
        with self._lock:
            return self._profiles.pop(str(provider_id).strip().lower(), None) is not None

    def clear(self) -> None:
        with self._lock:
            self._profiles.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._profiles)


GLOBAL_PROFILES = ProviderProfileRegistry()

_ACTIVE_REGISTRY = threading.local()
_DISCOVERY_LOCK = threading.RLock()
_LOADED_PLUGINS: dict[str, float] = {}


def register_provider(profile: ProviderProfile, *, override: bool = False) -> ProviderProfile:
    """Register into the active discovery registry (or the global one)."""
    active: ProviderProfileRegistry | None = getattr(_ACTIVE_REGISTRY, "registry", None)
    registry = active if active is not None else GLOBAL_PROFILES
    return registry.register(profile, override=override)


def get_profile(provider_id: str | None) -> ProviderProfile | None:
    return GLOBAL_PROFILES.get(provider_id)


def list_profiles() -> list[ProviderProfile]:
    return GLOBAL_PROFILES.list()


@dataclass(frozen=True)
class LoadReport:
    """Outcome of one discovery pass."""

    loaded: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    errors: dict[str, str] | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def default_provider_plugins_dir() -> Path:
    """``$HEX_HOME/providers`` resolved at call time (never at import)."""
    home = os.getenv("HEX_CONFIG_DIR") or os.getenv("HEX_HOME") or ""
    root = Path(home) if home.strip() else Path.home() / ".hex"
    return root / "providers"


def _profiles_from_module(module: Any) -> list[ProviderProfile]:
    """Collect profiles a plugin module exposes as PROFILE/PROFILES."""
    found: list[ProviderProfile] = []
    single = getattr(module, "PROFILE", None)
    if isinstance(single, ProviderProfile):
        found.append(single)
    many = getattr(module, "PROFILES", None)
    if many:
        for item in many:
            if isinstance(item, ProviderProfile):
                found.append(item)
    return found


def _exec_plugin_module(path: Path, registry: ProviderProfileRegistry) -> list[ProviderProfile]:
    module_name = f"hex_provider_plugin_{path.stem}_{abs(hash(str(path.resolve())))}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create an import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    previous = getattr(_ACTIVE_REGISTRY, "registry", None)
    _ACTIVE_REGISTRY.registry = registry
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    finally:
        _ACTIVE_REGISTRY.registry = previous
    return _profiles_from_module(module)


def load_provider_profiles(
    directory: str | Path | None = None,
    *,
    registry: ProviderProfileRegistry | None = None,
    load_entry_points: bool = False,
) -> LoadReport:
    """Load provider plugins from *directory* (default ``$HEX_HOME/providers``).

    Filesystem plugins are an explicit user install, so their profiles register
    with ``override=True``; the precedence guard still stops a ``user`` profile
    from replacing an ``entrypoint`` one. A broken plugin is logged and skipped.
    """
    target = registry if registry is not None else GLOBAL_PROFILES
    root = Path(directory) if directory is not None else default_provider_plugins_dir()
    loaded: list[str] = []
    skipped: list[str] = []
    errors: dict[str, str] = {}

    if root.is_dir():
        for path in sorted(root.glob("*.py")):
            if path.name.startswith("_"):
                continue
            resolved = str(path.resolve())
            try:
                mtime = path.stat().st_mtime
            except OSError as exc:
                errors[str(path)] = f"{type(exc).__name__}: {exc}"
                continue
            with _DISCOVERY_LOCK:
                if _LOADED_PLUGINS.get(resolved) == mtime:
                    skipped.append(str(path))
                    continue
                try:
                    profiles = _exec_plugin_module(path, target)
                    for profile in profiles:
                        source = "user" if profile.source == "builtin" else profile.source
                        target.register(
                            ProviderProfile(
                                spec=profile.spec,
                                source=source,
                                version=profile.version,
                                resolve_api_key=profile.resolve_api_key,
                                resolve_base_url=profile.resolve_base_url,
                                build_headers=profile.build_headers,
                                clamp_reasoning=profile.clamp_reasoning,
                                catalog=profile.catalog,
                            ),
                            override=True,
                        )
                    _LOADED_PLUGINS[resolved] = mtime
                    loaded.append(str(path))
                except Exception as exc:  # a broken plugin must never crash startup
                    errors[str(path)] = f"{type(exc).__name__}: {exc}"
                    logger.warning("Provider plugin %s failed to load: %s", path, exc)

    if load_entry_points:
        entry_report = load_entry_point_profiles(target)
        loaded.extend(entry_report.loaded)
        skipped.extend(entry_report.skipped)
        errors.update(entry_report.errors or {})

    return LoadReport(tuple(loaded), tuple(skipped), errors)


def load_entry_point_profiles(registry: ProviderProfileRegistry | None = None) -> LoadReport:
    """Load providers published under the ``hex.providers`` entry-point group."""
    target = registry if registry is not None else GLOBAL_PROFILES
    loaded: list[str] = []
    errors: dict[str, str] = {}
    try:
        from importlib.metadata import entry_points

        selected = entry_points(group=ENTRY_POINT_GROUP)
    except Exception as exc:  # metadata backends vary by Python version
        return LoadReport((), (), {"<entry points>": f"{type(exc).__name__}: {exc}"})
    for entry in selected:
        try:
            profile = entry.load()
            if callable(profile):
                profile = profile()
            if not isinstance(profile, ProviderProfile):
                raise TypeError(f"entry point {entry.name!r} did not return a ProviderProfile")
            target.register(
                ProviderProfile(
                    spec=profile.spec,
                    source="entrypoint",
                    version=profile.version,
                    resolve_api_key=profile.resolve_api_key,
                    resolve_base_url=profile.resolve_base_url,
                    build_headers=profile.build_headers,
                    clamp_reasoning=profile.clamp_reasoning,
                    catalog=profile.catalog,
                ),
                override=True,
            )
            loaded.append(f"{entry.name} ({entry.value})")
        except Exception as exc:
            errors[entry.name] = f"{type(exc).__name__}: {exc}"
            logger.warning("Provider entry point %s failed to load: %s", entry.name, exc)
    return LoadReport(tuple(loaded), (), errors)


def reset_provider_discovery() -> None:
    """Forget which plugin files were loaded (tests and long-lived processes)."""
    with _DISCOVERY_LOCK:
        _LOADED_PLUGINS.clear()


def load_user_provider_profiles(
    directory: str | Path | None = None,
    *,
    registry: ProviderProfileRegistry | None = None,
) -> LoadReport:
    """Load ``$HEX_HOME/providers`` and log per-plugin failures (never fatal)."""
    report = load_provider_profiles(directory, registry=registry)
    for plugin_path, error in (report.errors or {}).items():
        logger.warning("Provider plugin %s failed: %s", plugin_path, error)
    return report
