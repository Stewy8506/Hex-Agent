"""OS-keychain credential storage for extensions."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from harness_core.storage.vault_keychain import delete_secret, get_secret, store_secret

SERVICE = "HEX Extensions"
_SECRET_RE = re.compile(r"^\$\{secret:([a-z][a-z0-9_]{0,63})\}$")
_SENSITIVE_NAME_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)


class ExtensionSecretError(RuntimeError):
    """An extension credential is unavailable or invalid."""


def _account(extension_id: str, key: str) -> str:
    return f"{extension_id}/{key}"


def set_secret(extension_id: str, key: str, value: str, manifest: dict[str, Any]) -> None:
    declared = {item["key"] for item in manifest.get("secrets", [])}
    if key not in declared:
        raise ExtensionSecretError(f"Secret '{key}' is not declared by extension '{extension_id}'.")
    if not isinstance(value, str) or not value:
        raise ExtensionSecretError("Extension secret must be a non-empty string.")
    store_secret(SERVICE, _account(extension_id, key), value)


def delete_extension_secret(extension_id: str, key: str) -> bool:
    return delete_secret(SERVICE, _account(extension_id, key))


def delete_all_secrets(extension_id: str, manifest: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    for item in manifest.get("secrets", []):
        if not delete_extension_secret(extension_id, item["key"]):
            failures.append(item["key"])
    return failures


def secret_metadata(extension_id: str, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            **item,
            "configured": get_secret(SERVICE, _account(extension_id, item["key"])) is not None,
        }
        for item in manifest.get("secrets", [])
    ]


def missing_required_secrets(extension_id: str, manifest: dict[str, Any]) -> list[str]:
    return [
        item["key"]
        for item in manifest.get("secrets", [])
        if item.get("required")
        and get_secret(SERVICE, _account(extension_id, item["key"])) is None
    ]


def resolve_server_spec(
    extension_id: str,
    server_name: str,
    spec: dict[str, Any],
    manifest: dict[str, Any],
    extension_root: Path,
) -> dict[str, Any]:
    """Resolve secret placeholders into an ephemeral child-process configuration."""
    declared = {item["key"] for item in manifest.get("secrets", [])}
    resolved = dict(spec)

    def resolve_value(key: str, value: str) -> str:
        match = _SECRET_RE.fullmatch(value)
        if not match:
            if _SENSITIVE_NAME_RE.search(key):
                raise ExtensionSecretError(
                    f"MCP server '{server_name}' field '{key}' must reference a declared secret."
                )
            return value
        secret_key = match.group(1)
        if secret_key not in declared:
            raise ExtensionSecretError(
                f"MCP server '{server_name}' references undeclared secret '{secret_key}'."
            )
        secret = get_secret(SERVICE, _account(extension_id, secret_key))
        if secret is None:
            raise ExtensionSecretError(
                f"MCP server '{server_name}' is missing required secret '{secret_key}'."
            )
        return secret

    for field in ("env", "headers"):
        if field in resolved:
            resolved[field] = {
                key: resolve_value(key, value)
                for key, value in resolved[field].items()
            }
    cwd = resolved.get("cwd")
    if cwd:
        resolved["cwd"] = str((extension_root / cwd).resolve())
        if not Path(resolved["cwd"]).is_relative_to(extension_root.resolve()):
            raise ExtensionSecretError(f"MCP server '{server_name}' cwd escapes the extension.")
    return resolved
