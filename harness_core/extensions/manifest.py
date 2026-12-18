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
    "hooks:subscribe",
    "tools:register",
    "commands:register",
    "providers:register",
    "platforms:register",
    "memory:register",
    "browser:register",
    "context:register",
    "image:register",
    "video:register",
    "delegation:register",
    "cron:register",
}
_SENSITIVE_ENV_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_THEME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
_FIELD_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}(?:\.[A-Za-z_][A-Za-z0-9_-]{0,63}){0,4}$")
_THEME_COLORS = {"accent", "background", "surface", "border", "text", "textMuted"}
_CARD_TYPES = {"text", "number", "boolean"}
_PLUGIN_API_VERSION = 2
PLUGIN_KINDS: dict[str, str] = {
    "hook": "hooks:subscribe",
    "tool": "tools:register",
    "command": "commands:register",
    "provider": "providers:register",
    "platform": "platforms:register",
    "memory": "memory:register",
    "theme": "theme",
    "browser": "browser:register",
    "context-engine": "context:register",
    "image-generation": "image:register",
    "video-generation": "video:register",
    "delegation": "delegation:register",
    "cron": "cron:register",
}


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


def _exact_fields(item: dict[str, Any], allowed: set[str], location: str) -> None:
    if set(item) - allowed:
        raise ExtensionManifestError(f"{location} contains unsupported fields.")


def _validate_themes(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 8:
        raise ExtensionManifestError("Extension themes must be a list of at most 8 objects.")
    themes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ExtensionManifestError("Each extension theme must be an object.")
        _exact_fields(item, {"id", "name", "description", "colors"}, "Theme")
        theme_id = item.get("id")
        if not isinstance(theme_id, str) or not _THEME_ID_RE.fullmatch(theme_id) or theme_id in seen:
            raise ExtensionManifestError("Theme ids must be unique lowercase identifiers.")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ExtensionManifestError("Theme names must contain 1-120 characters.")
        description = item.get("description", "")
        colors = item.get("colors")
        if not isinstance(description, str) or len(description) > 300:
            raise ExtensionManifestError("Theme descriptions must contain at most 300 characters.")
        if not isinstance(colors, dict) or not colors or set(colors) - _THEME_COLORS:
            raise ExtensionManifestError("Theme colors must use supported non-empty color tokens.")
        normalized_colors: dict[str, str] = {}
        for token, color in colors.items():
            if not isinstance(color, str) or not _COLOR_RE.fullmatch(color):
                raise ExtensionManifestError("Theme colors must be opaque #RRGGBB values.")
            normalized_colors[token] = color.lower()
        seen.add(theme_id)
        themes.append({"id": theme_id, "name": name.strip(), "description": description.strip(), "colors": normalized_colors})
    return themes


def _validate_structured_cards(value: Any, extension_id: str, servers: set[str]) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 32:
        raise ExtensionManifestError("structuredCards must be a list of at most 32 objects.")
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ExtensionManifestError("Each structured card must be an object.")
        _exact_fields(item, {"toolName", "title", "fields"}, "Structured card")
        tool_name = item.get("toolName")
        if not isinstance(tool_name, str) or len(tool_name) > 240 or tool_name in seen:
            raise ExtensionManifestError("Structured card tool names must be unique and bounded.")
        prefix = f"ext:{extension_id}:"
        if not tool_name.startswith(prefix):
            raise ExtensionManifestError("Structured cards can only bind their owning extension's tools.")
        owner_tool = tool_name[len(prefix):]
        server_name, separator, tool = owner_tool.partition("__")
        if not separator or server_name not in servers or not tool:
            raise ExtensionManifestError("Structured card tool must belong to a declared MCP server.")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            raise ExtensionManifestError("Structured card titles must contain 1-120 characters.")
        fields = item.get("fields")
        if not isinstance(fields, list) or not 1 <= len(fields) <= 8:
            raise ExtensionManifestError("Structured cards must declare 1-8 fields.")
        normalized_fields: list[dict[str, str]] = []
        paths: set[str] = set()
        for field in fields:
            if not isinstance(field, dict):
                raise ExtensionManifestError("Structured card fields must be objects.")
            _exact_fields(field, {"label", "path", "type"}, "Structured card field")
            label, path, field_type = field.get("label"), field.get("path"), field.get("type")
            if not isinstance(label, str) or not label.strip() or len(label) > 80:
                raise ExtensionManifestError("Structured field labels must contain 1-80 characters.")
            if not isinstance(path, str) or not _FIELD_PATH_RE.fullmatch(path) or path in paths:
                raise ExtensionManifestError("Structured field paths must be unique dotted object paths.")
            if field_type not in _CARD_TYPES:
                raise ExtensionManifestError("Structured field types must be text, number, or boolean.")
            paths.add(path)
            normalized_fields.append({"label": label.strip(), "path": path, "type": field_type})
        seen.add(tool_name)
        cards.append({"toolName": tool_name, "title": title.strip(), "fields": normalized_fields})
    return cards


def _validate_plugin_section(value: Any, root: Path, permissions: set[str]) -> dict[str, Any] | None:
    """Validate the optional executable-plugin section of a manifest."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ExtensionManifestError("Extension plugin section must be an object.")
    _exact_fields(value, {"apiVersion", "entry", "kinds", "isolation"}, "Plugin")
    api_version = value.get("apiVersion")
    if isinstance(api_version, bool) or api_version != _PLUGIN_API_VERSION:
        raise ExtensionManifestError(f"Plugin apiVersion must be {_PLUGIN_API_VERSION}.")
    entry = value.get("entry")
    if (
        not isinstance(entry, str)
        or not _relative_pattern(entry.strip())
        or Path(entry.strip()).suffix != ".py"
    ):
        raise ExtensionManifestError("Plugin entry must be a relative .py path inside the extension.")
    entry = entry.strip()
    raw_entry = root / entry
    if raw_entry.exists():
        resolved = raw_entry.resolve()
        if raw_entry.is_symlink() or not resolved.is_relative_to(root.resolve()):
            raise ExtensionManifestError("Plugin entry must stay inside the extension bundle.")
    kinds = value.get("kinds")
    if not isinstance(kinds, list) or not kinds or any(not isinstance(kind, str) for kind in kinds):
        raise ExtensionManifestError("Plugin kinds must be a non-empty list of strings.")
    unknown = sorted(set(kinds) - set(PLUGIN_KINDS))
    if unknown:
        raise ExtensionManifestError(f"Unsupported plugin kinds: {', '.join(unknown)}.")
    if len(set(kinds)) != len(kinds):
        raise ExtensionManifestError("Plugin kinds must be unique.")
    for kind in kinds:
        required = PLUGIN_KINDS[kind]
        if required not in permissions:
            raise ExtensionManifestError(f"Plugin kind '{kind}' requires the '{required}' permission.")
    isolation = value.get("isolation", "in_process")
    if isolation not in ("in_process", "subprocess"):
        raise ExtensionManifestError("Plugin isolation must be 'in_process' or 'subprocess'.")
    normalized: dict[str, Any] = {"apiVersion": _PLUGIN_API_VERSION, "entry": entry, "kinds": sorted(kinds)}
    if isolation != "in_process":
        normalized["isolation"] = isolation
    return normalized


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
    icon_rel = manifest.get("icon")
    if icon_rel is not None:
        if not isinstance(icon_rel, str) or not _relative_pattern(icon_rel.strip()):
            raise ExtensionManifestError("Extension icon must be a relative path inside the bundle.")
        icon_clean = icon_rel.strip()
        if Path(icon_clean).suffix.lower() not in {".png", ".svg", ".webp", ".jpg", ".jpeg", ".ico"}:
            raise ExtensionManifestError("Extension icon must be a PNG, SVG, WebP, JPG, or ICO asset.")
        resolved_icon = (root / icon_clean).resolve()
        if resolved_icon.is_file() and not resolved_icon.is_symlink() and resolved_icon.is_relative_to(root.resolve()):
            manifest["icon"] = icon_clean
        else:
            manifest.pop("icon", None)

    permissions = manifest.get("permissions", [])
    if not isinstance(permissions, list) or any(not isinstance(p, str) for p in permissions):
        raise ExtensionManifestError("Extension permissions must be a list of strings.")
    unknown = sorted(set(permissions) - _ALLOWED_PERMISSIONS)
    if unknown:
        raise ExtensionManifestError(f"Unsupported extension permissions: {', '.join(unknown)}.")
    manifest["permissions"] = sorted(set(permissions))

    plugin = _validate_plugin_section(manifest.get("plugin"), root, set(manifest["permissions"]))
    if plugin is not None:
        manifest["plugin"] = plugin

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
    themes = _validate_themes(manifest.get("themes", []))
    if themes and "theme" not in manifest["permissions"]:
        raise ExtensionManifestError("Extensions declaring themes must request the 'theme' permission.")
    manifest["themes"] = themes
    cards = _validate_structured_cards(manifest.get("structuredCards", []), extension_id, set(normalized_servers))
    if cards and "structured-cards" not in manifest["permissions"]:
        raise ExtensionManifestError("Extensions declaring structured cards must request the 'structured-cards' permission.")
    manifest["structuredCards"] = cards
    if (
        not normalized_servers
        and not themes
        and not cards
        and plugin is None
        and not discover_skill_files(root, manifest)
    ):
        raise ExtensionManifestError("Extension must contain a skill, theme, structured card, MCP server, or plugin.")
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
