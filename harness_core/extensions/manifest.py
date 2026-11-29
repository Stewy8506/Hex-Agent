"""Validation and discovery for HEX extension manifests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

MANIFEST_NAME = "hex-extension.json"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]+$")
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_SECRET_RE = re.compile(r"^\$\{secret:([a-z][a-z0-9_]{0,63})\}$")
_ALLOWED_PERMISSIONS = {
    "mcp:stdio",
    "mcp:http",
    "secrets",
    "theme",
    "structured-cards",
}
_SENSITIVE_ENV_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)


class ExtensionManifestError(ValueError):
    """An extension manifest is malformed or requests unsupported capabilities."""


def canonical_manifest(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def manifest_sha256(manifest: dict[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(canonical_manifest(manifest).encode("utf-8")).hexdigest()


def _relative_pattern(value: str) -> bool:
    path = Path(value)
    return bool(value) and not path.is_absolute() and ".." not in path.parts


def _validate_secret_placeholders(value: str, declared: set[str], location: str) -> None:
    match = _SECRET_RE.fullmatch(value)
    if match:
        if match.group(1) not in declared:
            raise ExtensionManifestError(
                f"{location} references undeclared secret '{match.group(1)}'."
            )
        return
    if "${secret:" in value:
        raise ExtensionManifestError(
            f"{location} must use a whole-value reference like ${{secret:api_key}}."
        )


def load_manifest(root: Path | str) -> dict[str, Any]:
    """Load and strictly validate ``hex-extension.json`` from an extension root."""
    root = Path(root)
    path = root / MANIFEST_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ExtensionManifestError(f"Missing {MANIFEST_NAME} in {root}.") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ExtensionManifestError(f"Cannot read {MANIFEST_NAME}: {type(exc).__name__}.") from exc
    if not isinstance(raw, dict):
        raise ExtensionManifestError("Extension manifest must be a JSON object.")

    manifest = dict(raw)
    extension_id = str(manifest.get("id", "")).strip()
    if not _ID_RE.fullmatch(extension_id):
        raise ExtensionManifestError("Extension id must be lowercase letters, digits, dots, or dashes.")
    name = str(manifest.get("name", "")).strip()
    if not name or len(name) > 120:
        raise ExtensionManifestError("Extension name must contain 1-120 characters.")
    version = str(manifest.get("version", "")).strip()
    if not _VERSION_RE.fullmatch(version):
        raise ExtensionManifestError("Extension version must use semantic versioning.")
    manifest["id"] = extension_id
    manifest["name"] = name
    manifest["version"] = version
    manifest["description"] = str(manifest.get("description", "")).strip()[:1000]
    manifest["author"] = str(manifest.get("author", "")).strip()[:200]
    manifest["homepage"] = str(manifest.get("homepage", "")).strip()
    if manifest["homepage"] and not manifest["homepage"].startswith(("https://", "http://")):
        raise ExtensionManifestError("Extension homepage must be an HTTP(S) URL.")
    manifest["license"] = str(manifest.get("license", "")).strip()[:100]
    manifest["category"] = str(manifest.get("category", "Tools & Automation")).strip()[:80]

    permissions = manifest.get("permissions", [])
    if not isinstance(permissions, list) or any(not isinstance(p, str) for p in permissions):
        raise ExtensionManifestError("Extension permissions must be a list of strings.")
    unknown = sorted(set(permissions) - _ALLOWED_PERMISSIONS)
    if unknown:
        raise ExtensionManifestError(f"Unsupported extension permissions: {', '.join(unknown)}.")
    manifest["permissions"] = sorted(set(permissions))

    secret_defs = manifest.get("secrets", [])
    if not isinstance(secret_defs, list):
        raise ExtensionManifestError("Extension secrets must be a list.")
    normalized_secrets: list[dict[str, Any]] = []
    declared: set[str] = set()
    for item in secret_defs:
        if not isinstance(item, dict):
            raise ExtensionManifestError("Each secret declaration must be an object.")
        key = str(item.get("key", "")).strip()
        if not _KEY_RE.fullmatch(key) or key in declared:
            raise ExtensionManifestError("Secret keys must be unique lowercase identifiers.")
        declared.add(key)
        normalized_secrets.append(
            {
                "key": key,
                "label": str(item.get("label", key)).strip()[:120],
                "required": bool(item.get("required", False)),
                "description": str(item.get("description", "")).strip()[:300],
            }
        )
    manifest["secrets"] = normalized_secrets
    if declared and "secrets" not in manifest["permissions"]:
        raise ExtensionManifestError("Extensions declaring secrets must request the 'secrets' permission.")

    skills = manifest.get("skills")
    if skills is None:
        skills = ["SKILL.md", "skills/*/SKILL.md"]
    if not isinstance(skills, list) or any(not isinstance(p, str) for p in skills):
        raise ExtensionManifestError("Extension skills must be a list of relative glob patterns.")
    if any(not _relative_pattern(p) or not p.endswith("SKILL.md") for p in skills):
        raise ExtensionManifestError("Skill patterns must be relative paths ending in SKILL.md.")
    manifest["skills"] = skills

    servers = manifest.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ExtensionManifestError("mcpServers must be an object.")
    normalized_servers: dict[str, dict[str, Any]] = {}
    for server_name, spec in servers.items():
        if not isinstance(server_name, str) or not _KEY_RE.fullmatch(server_name):
            raise ExtensionManifestError("MCP server names must be lowercase identifiers.")
        if not isinstance(spec, dict):
            raise ExtensionManifestError(f"MCP server '{server_name}' must be an object.")
        normalized = dict(spec)
        command = normalized.get("command")
        url = normalized.get("url") or normalized.get("endpoint_url")
        if command is None and not url:
            raise ExtensionManifestError(f"MCP server '{server_name}' needs a command or URL.")
        if command is not None:
            if not isinstance(command, list) or not command or any(not isinstance(c, str) or not c for c in command):
                raise ExtensionManifestError(f"MCP server '{server_name}' command must be an argv array.")
            if "mcp:stdio" not in manifest["permissions"]:
                raise ExtensionManifestError(f"MCP server '{server_name}' requires 'mcp:stdio' permission.")
        if url:
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise ExtensionManifestError(f"MCP server '{server_name}' URL must be HTTP(S).")
            if "mcp:http" not in manifest["permissions"]:
                raise ExtensionManifestError(f"MCP server '{server_name}' requires 'mcp:http' permission.")
            normalized["url"] = url
        cwd = normalized.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not _relative_pattern(cwd)):
            raise ExtensionManifestError(f"MCP server '{server_name}' cwd must stay inside the extension.")
        for field in ("env", "headers"):
            values = normalized.get(field, {})
            if not isinstance(values, dict):
                raise ExtensionManifestError(f"MCP server '{server_name}' {field} must be an object.")
            for key, value in values.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ExtensionManifestError(f"MCP server '{server_name}' {field} values must be strings.")
                location = f"mcpServers.{server_name}.{field}.{key}"
                _validate_secret_placeholders(value, declared, location)
                if _SENSITIVE_ENV_RE.search(key) and not _SECRET_RE.fullmatch(value):
                    raise ExtensionManifestError(f"{location} must reference a declared secret.")
        normalized_servers[server_name] = normalized
    themes = manifest.get("themes", [])
    if not isinstance(themes, list) or any(not isinstance(item, dict) for item in themes):
        raise ExtensionManifestError("Extension themes must be a list of objects.")
    if themes and "theme" not in manifest["permissions"]:
        raise ExtensionManifestError("Extensions declaring themes must request the 'theme' permission.")
    manifest["themes"] = themes
    if not normalized_servers and not themes and not discover_skill_files(root, manifest):
        raise ExtensionManifestError("Extension must contain a skill, theme, or MCP server.")
    return manifest


def discover_skill_files(root: Path | str, manifest: dict[str, Any]) -> list[Path]:
    root = Path(root).resolve()
    found: dict[str, Path] = {}
    for pattern in manifest.get("skills", []):
        for match in sorted(root.glob(pattern)):
            if not match.is_file() or match.is_symlink():
                continue
            resolved = match.resolve()
            if not resolved.is_relative_to(root):
                continue
            found[str(resolved)] = resolved
    return sorted(found.values(), key=lambda p: str(p))
