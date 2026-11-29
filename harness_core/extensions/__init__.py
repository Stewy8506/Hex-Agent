"""HEX extension manifests, lifecycle, and keychain-backed credentials."""

from harness_core.extensions.lifecycle import ExtensionManager
from harness_core.extensions.manifest import (
    ExtensionManifestError,
    discover_skill_files,
    load_manifest,
)
from harness_core.extensions.secrets import ExtensionSecretError
from harness_core.extensions.store import ExtensionStore

__all__ = [
    "ExtensionManager",
    "ExtensionManifestError",
    "ExtensionSecretError",
    "ExtensionStore",
    "discover_skill_files",
    "load_manifest",
]
