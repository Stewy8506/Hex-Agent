"""HEX extension manifests, lifecycle, and keychain-backed credentials."""

from __future__ import annotations

from typing import Any

__all__ = [
    "ExtensionManager",
    "ExtensionManifestError",
    "ExtensionSecretError",
    "ExtensionStore",
    "discover_skill_files",
    "load_manifest",
]


def __getattr__(name: str) -> Any:
    if name == "ExtensionManager":
        from harness_core.extensions.lifecycle import ExtensionManager

        return ExtensionManager
    if name in {"ExtensionManifestError", "discover_skill_files", "load_manifest"}:
        from harness_core.extensions import manifest

        return getattr(manifest, name)
    if name == "ExtensionSecretError":
        from harness_core.extensions.secrets import ExtensionSecretError

        return ExtensionSecretError
    if name == "ExtensionStore":
        from harness_core.extensions.store import ExtensionStore

        return ExtensionStore
    raise AttributeError(name)
