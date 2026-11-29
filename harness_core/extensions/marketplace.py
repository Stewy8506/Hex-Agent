"""Bounded, read-only marketplace discovery and source materialization."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlsplit

from harness_core.extensions.manifest import (
    ExtensionManifestError,
    MANIFEST_NAME,
    load_manifest,
)

OFFICIAL_REGISTRY_URL = "https://registry.modelcontextprotocol.io"
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_SEARCH_RESULTS = 50
MAX_GIT_FILES = 5000
_NAME_RE = re.compile(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_SECRET_NAME_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH)", re.I)
JsonTransport = Callable[[str, dict[str, str], float], dict[str, Any]]


class MarketplaceError(RuntimeError):
    """A marketplace or remote source operation failed safely."""


@dataclass(frozen=True)
class MarketplaceSource:
    id: str
    name: str
    kind: str
    url: str
    ref: str | None = None


@dataclass(frozen=True)
class MarketplaceEntry:
    id: str
    name: str
    description: str
    version: str
    author: str
    homepage: str
    category: str
    permissions: list[str]
    source: dict[str, Any]
    installable: bool
    unavailable_reason: str = ""
    updated_at: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "author": self.author,
            "homepage": self.homepage,
            "category": self.category,
            "permissions": self.permissions,
            "source": self.source,
            "installable": self.installable,
            "unavailableReason": self.unavailable_reason,
            "updatedAt": self.updated_at,
        }


def _public_addresses(hostname: str, port: int) -> list[str]:
    try:
        addresses = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise MarketplaceError("URL hostname could not be resolved.") from exc
    resolved: list[str] = []
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global or ip.is_multicast:
            raise MarketplaceError("URL must resolve only to public unicast addresses.")
        resolved.append(str(ip))
    if not resolved:
        raise MarketplaceError("URL hostname could not be resolved.")
    return list(dict.fromkeys(resolved))


def validate_public_https_url(
    value: str, *, resolve: bool = True, allow_query: bool = True
) -> str:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise MarketplaceError("URL must be a valid HTTPS URL.")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise MarketplaceError("URL must be a valid HTTPS URL.") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise MarketplaceError("Only credential-free HTTPS URLs without fragments are allowed.")
    if parsed.query and not allow_query:
        raise MarketplaceError("Marketplace source URLs cannot contain query parameters.")
    if resolve:
        _public_addresses(parsed.hostname, port or 443)
    return value


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, hostname: str, port: int, addresses: list[str], timeout: float) -> None:
        super().__init__(hostname, port, timeout=timeout, context=ssl.create_default_context())
        self.addresses = addresses

    def connect(self) -> None:
        last_error: OSError | None = None
        for address in self.addresses:
            try:
                raw = socket.create_connection((address, self.port), self.timeout)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as exc:
                if "raw" in locals():
                    raw.close()
                last_error = exc
        raise last_error or OSError("No validated marketplace address is available.")


def _get_json(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    validate_public_https_url(url, resolve=False)
    parsed = urlsplit(url)
    port = parsed.port or 443
    addresses = _public_addresses(parsed.hostname or "", port)
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    connection = _PinnedHTTPSConnection(parsed.hostname or "", port, addresses, timeout)
    try:
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise MarketplaceError("Marketplace redirects and non-success responses are not accepted.")
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json" and not content_type.endswith("+json"):
            raise MarketplaceError("Marketplace response must be JSON.")
        length = response.getheader("Content-Length")
        if length is not None and (not length.isdigit() or int(length) > MAX_JSON_BYTES):
            raise MarketplaceError("Marketplace response exceeds the size limit.")
        payload = response.read(MAX_JSON_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise MarketplaceError(f"Marketplace request failed: {type(exc).__name__}.") from exc
    finally:
        connection.close()
    if len(payload) > MAX_JSON_BYTES:
        raise MarketplaceError("Marketplace response exceeds the size limit.")
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MarketplaceError("Marketplace returned invalid JSON.") from exc
    if not isinstance(value, dict):
        raise MarketplaceError("Marketplace response must be a JSON object.")
    return value


def _clean_text(
    value: Any,
    limit: int,
    *,
    required: bool = False,
    truncate: bool = False,
    single_line: bool = False,
) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise MarketplaceError("Marketplace returned an invalid text field.")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(ord(c) < 32 and c not in "\n\t" for c in normalized):
        raise MarketplaceError("Marketplace returned an oversized or invalid text field.")
    if single_line:
        normalized = " ".join(normalized.split())
    else:
        normalized = normalized.strip()
    if required and not normalized:
        raise MarketplaceError("Marketplace returned an empty required field.")
    if len(normalized) > limit:
        if truncate:
            if limit <= 1:
                return normalized[:limit]
            return normalized[: limit - 1].rstrip() + "…"
        raise MarketplaceError("Marketplace returned an oversized or invalid text field.")
    return normalized


def _secret_key(name: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48] or "credential"
    if not base[0].isalpha():
        base = "credential_" + base
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _input_value(item: dict[str, Any], *, secret: bool) -> tuple[str | None, bool]:
    value = item.get("value", item.get("default"))
    required = item.get("isRequired") is True
    if secret:
        return None, required
    if value is not None:
        if not isinstance(value, (str, int, float, bool)):
            raise MarketplaceError("Registry input value has an unsupported type.")
        return str(value), required
    return None, required


def _substitute_url(
    template: str,
    variables: Any,
    secrets: list[dict[str, Any]],
    used: set[str],
    *,
    resolve: bool = True,
) -> str:
    if not isinstance(template, str) or len(template) > 4096:
        raise MarketplaceError("Registry transport URL is invalid.")
    definitions = {item.get("name"): item for item in variables or [] if isinstance(item, dict)}
    missing = set(re.findall(r"\{([^{}]+)\}", template)) - set(definitions)
    if missing:
        raise MarketplaceError("Registry transport URL references an undefined variable.")
    result = template
    for name, item in definitions.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
            raise MarketplaceError("Registry variable name is invalid.")
        marker = "{" + name + "}"
        if marker not in result:
            continue
        is_secret = item.get("isSecret") is True or bool(_SECRET_NAME_RE.search(name))
        if is_secret:
            raise MarketplaceError("Secret values cannot be placed in transport URLs.")
        value, required = _input_value(item, secret=False)
        if value is None:
            if required:
                raise MarketplaceError(f"Registry URL variable '{name}' requires configuration.")
            continue
        if len(value) > 1024 or any(c in value for c in "/?#@{}\\\r\n\t "):
            raise MarketplaceError("Registry URL variable is not URL-safe.")
        result = result.replace(marker, value)
    validate_public_https_url(result, resolve=resolve)
    return result


def registry_entry_to_manifest(
    server: dict[str, Any],
    registry_url: str,
    *,
    resolve_urls: bool = True,
) -> tuple[dict[str, Any], str]:
    name = _clean_text(server.get("name"), 255, required=True)
    if not _NAME_RE.fullmatch(name):
        raise MarketplaceError("Registry server name is invalid.")
    version = _clean_text(server.get("version"), 255, required=True)
    if not _VERSION_RE.fullmatch(version):
        raise MarketplaceError("Registry server version must be exact semantic versioning.")
    extension_id = name.lower().replace("/", ".")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", extension_id):
        raise MarketplaceError("Registry server cannot be mapped to a HEX extension id.")
    title = _clean_text(server.get("title"), 120, truncate=True, single_line=True)
    description = (
        _clean_text(server.get("description"), 280, truncate=True, single_line=True)
        or title
        or f"MCP server from {name}."
    )
    repository = server.get("repository")
    homepage = ""
    if isinstance(repository, dict):
        try:
            homepage = _clean_text(repository.get("url"), 2000, truncate=True, single_line=True)
        except MarketplaceError:
            homepage = ""
    if homepage and urlsplit(homepage).scheme not in {"http", "https"}:
        homepage = ""
    manifest: dict[str, Any] = {
        "id": extension_id,
        "name": title or name.split("/", 1)[1],
        "version": version,
        "description": description,
        "author": name.split("/", 1)[0],
        "homepage": homepage,
        "license": "",
        "category": "Connectors",
        "permissions": [],
        "skills": [],
        "mcpServers": {},
        "secrets": [],
        "registry": {"url": registry_url, "serverName": name},
    }
    remotes = server.get("remotes") or []
    packages = server.get("packages") or []
    if not isinstance(remotes, list) or not isinstance(packages, list):
        raise MarketplaceError("Registry transport metadata is invalid.")
    if packages and not remotes:
        unsupported = sorted({str(p.get("registryType", "unknown")) for p in packages if isinstance(p, dict)})
        return manifest, f"Package execution is not enabled ({', '.join(unsupported)})."
    selected: dict[str, Any] | None = None
    for remote in remotes:
        if not isinstance(remote, dict):
            continue
        if remote.get("type") in {"streamable-http", "sse"} and isinstance(remote.get("url"), str):
            selected = remote
            break
    if selected is None:
        return manifest, "No supported HTTPS remote transport is available."
    secrets: list[dict[str, Any]] = []
    used: set[str] = set()
    headers: dict[str, str] = {}
    inputs = selected.get("headers") or []
    if not isinstance(inputs, list):
        raise MarketplaceError("Registry header inputs are invalid.")
    for item in inputs:
        if not isinstance(item, dict):
            raise MarketplaceError("Registry header input is invalid.")
        header_name = _clean_text(item.get("name"), 200, required=True)
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", header_name):
            raise MarketplaceError("Registry header name is invalid.")
        is_secret = item.get("isSecret") is True or bool(_SECRET_NAME_RE.search(header_name))
        value, required = _input_value(item, secret=is_secret)
        if is_secret:
            key = _secret_key(header_name, used)
            secrets.append({
                "key": key,
                "label": _clean_text(item.get("description"), 120, truncate=True, single_line=True) or header_name,
                "required": required,
                "description": _clean_text(item.get("description"), 300, truncate=True, single_line=True),
            })
            headers[header_name] = "${secret:" + key + "}"
        elif value is not None:
            headers[header_name] = value
        elif required:
            raise MarketplaceError(f"Registry header '{header_name}' requires configuration.")
    url = _substitute_url(selected["url"], selected.get("variables"), secrets, used, resolve=resolve_urls)
    manifest["permissions"] = ["mcp:http"] + (["secrets"] if secrets else [])
    manifest["secrets"] = secrets
    manifest["mcpServers"] = {"remote": {"url": url, "headers": headers}}
    return manifest, ""


class RegistryClient:
    def __init__(
        self,
        base_url: str = OFFICIAL_REGISTRY_URL,
        transport: JsonTransport | None = None,
    ) -> None:
        self.base_url = validate_public_https_url(
            base_url.rstrip("/"), allow_query=False
        ).rstrip("/")
        self.transport = transport or _get_json

    def search(self, query: str = "", *, cursor: str | None = None, limit: int = 30) -> dict[str, Any]:
        query = _clean_text(query, 200)
        limit = max(1, min(limit, MAX_SEARCH_RESULTS))
        params = {"version": "latest", "limit": str(limit)}
        if query:
            params["search"] = query
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
                raise MarketplaceError("Pagination cursor is invalid.")
            params["cursor"] = cursor
        url = self.base_url + "/v0.1/servers?" + urlencode(params)
        payload = self.transport(url, {"Accept": "application/json", "User-Agent": "HEX-Extensions/1"}, 12.0)
        rows = payload.get("servers")
        metadata = payload.get("metadata")
        if not isinstance(rows, list) or len(rows) > MAX_SEARCH_RESULTS or not isinstance(metadata, dict):
            raise MarketplaceError("Registry search response is invalid.")
        entries: list[MarketplaceEntry] = []
        seen_ids: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("server"), dict):
                raise MarketplaceError("Registry result is invalid.")
            server = row["server"]
            official = row.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {})
            if (
                not isinstance(official, dict)
                or official.get("status", "active") != "active"
                or official.get("isLatest") is False
            ):
                continue
            try:
                manifest, reason = registry_entry_to_manifest(server, self.base_url, resolve_urls=False)
                updated_at = _clean_text(official.get("updatedAt"), 100, truncate=True)
            except MarketplaceError:
                continue
            if manifest["id"] in seen_ids:
                continue
            seen_ids.add(manifest["id"])
            entries.append(MarketplaceEntry(
                id=manifest["id"], name=manifest["name"], description=manifest["description"],
                version=manifest["version"], author=manifest["author"], homepage=manifest["homepage"],
                category=manifest["category"], permissions=manifest["permissions"],
                source={"kind": "mcp-registry", "registryUrl": self.base_url,
                        "serverName": manifest["registry"]["serverName"], "version": manifest["version"]},
                installable=not reason, unavailable_reason=reason,
                updated_at=updated_at,
            ))
        next_cursor = metadata.get("nextCursor")
        if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 4096):
            raise MarketplaceError("Registry pagination cursor is invalid.")
        return {"entries": [entry.public() for entry in entries], "nextCursor": next_cursor}

    def detail(self, server_name: str, version: str) -> dict[str, Any]:
        if not isinstance(server_name, str) or not _NAME_RE.fullmatch(server_name):
            raise MarketplaceError("Registry server name is invalid.")
        if version != "latest" and (not isinstance(version, str) or not _VERSION_RE.fullmatch(version)):
            raise MarketplaceError("Registry version must be exact semantic versioning or latest.")
        url = f"{self.base_url}/v0.1/servers/{quote(server_name, safe='')}/versions/{quote(version, safe='')}"
        payload = self.transport(url, {"Accept": "application/json", "User-Agent": "HEX-Extensions/1"}, 12.0)
        server = payload.get("server")
        if not isinstance(server, dict) or server.get("name") != server_name:
            raise MarketplaceError("Registry detail does not match the requested server.")
        if version != "latest" and server.get("version") != version:
            raise MarketplaceError("Registry detail does not match the requested server version.")
        official = payload.get("_meta", {}).get("io.modelcontextprotocol.registry/official", {})
        if not isinstance(official, dict) or official.get("status", "active") != "active":
            raise MarketplaceError("Registry server is not active.")
        manifest, reason = registry_entry_to_manifest(server, self.base_url)
        if reason:
            raise MarketplaceError(reason)
        return manifest


def _clone_git(url: str, ref: str | None, clone: Path) -> None:
    if ref and re.fullmatch(r"[0-9a-f]{40,64}", ref):
        _run_git(["init", "--quiet", str(clone)])
        _run_git(["-C", str(clone), "fetch", "--quiet", "--depth", "1", url, ref])
        _run_git(["-C", str(clone), "checkout", "--quiet", "--detach", "FETCH_HEAD"])
        return
    args = ["clone", "--quiet", "--depth", "1", "--single-branch", "--no-tags"]
    if ref:
        args.extend(["--branch", ref])
    args.extend([url, str(clone)])
    _run_git(args)


def validate_source_descriptor(source: Any, *, allow_local: bool = False) -> dict[str, Any]:
    if not isinstance(source, dict):
        raise MarketplaceError("Extension source must be an object.")
    kind = source.get("kind")
    if kind == "git":
        allowed = {"kind", "url", "ref", "path"}
        required = {"kind", "url"}
    elif kind == "mcp-registry":
        allowed = {"kind", "registryUrl", "serverName", "version"}
        required = {"kind", "serverName", "version"}
    elif kind == "local" and allow_local:
        allowed = {"kind", "path"}
        required = {"kind", "path"}
    else:
        raise MarketplaceError("Unsupported extension source kind.")
    if set(source) - allowed or not required.issubset(source):
        raise MarketplaceError("Extension source contains missing or unsupported fields.")
    normalized = dict(source)
    if kind == "git":
        normalized["url"] = validate_public_https_url(
            source["url"], resolve=False, allow_query=False
        )
        normalized["ref"] = validate_git_ref(source.get("ref"))
        relative = source.get("path", ".")
        if not isinstance(relative, str) or not relative or len(relative) > 1000 or "\x00" in relative:
            raise MarketplaceError("Git bundle path is invalid.")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise MarketplaceError("Git bundle path must stay inside the repository.")
        normalized["path"] = relative
    elif kind == "mcp-registry":
        normalized["registryUrl"] = validate_public_https_url(
            str(source.get("registryUrl", OFFICIAL_REGISTRY_URL)),
            resolve=False,
            allow_query=False,
        )
        if not isinstance(source.get("serverName"), str) or not _NAME_RE.fullmatch(source["serverName"]):
            raise MarketplaceError("Registry server name is invalid.")
        version = source.get("version")
        if version != "latest" and (not isinstance(version, str) or not _VERSION_RE.fullmatch(version)):
            raise MarketplaceError("Registry version must be exact semantic versioning or latest.")
    else:
        path = source.get("path")
        if not isinstance(path, str) or not path.strip() or len(path) > 4096 or "\x00" in path:
            raise MarketplaceError("Local extension path is invalid.")
    return normalized


def materialize_registry(source: dict[str, Any], destination: Path) -> tuple[Path, dict[str, Any], dict[str, str]]:
    source = validate_source_descriptor(source)
    registry_url = source.get("registryUrl", OFFICIAL_REGISTRY_URL)
    client = RegistryClient(str(registry_url))
    manifest = client.detail(str(source.get("serverName", "")), str(source.get("version", "")))
    destination.mkdir(parents=True, exist_ok=False)
    (destination / MANIFEST_NAME).write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return destination, manifest, {"source_kind": "registry", "source_ref": f"{client.base_url}#{manifest['registry']['serverName']}@{manifest['version']}"}


def validate_git_ref(ref: str | None) -> str | None:
    if ref is None:
        return None
    if not isinstance(ref, str) or not ref or len(ref) > 200 or ref.startswith("-") or any(c in ref for c in "\x00\r\n ~^:?*[\\"):
        raise MarketplaceError("Git ref is invalid.")
    return ref


def _run_git(args: list[str], timeout: int = 90) -> str:
    git = shutil.which("git")
    if git is None:
        raise MarketplaceError("Git is required for Git-backed extensions.")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        result = subprocess.run(
            [git, "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never", *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout, env=env, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MarketplaceError(f"Git source operation failed: {type(exc).__name__}.") from exc
    if result.returncode:
        raise MarketplaceError("Git source operation failed; check the URL, ref, and access.")
    return result.stdout.strip()


def _safe_bundle_path(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or len(relative) > 1000:
        raise MarketplaceError("Git bundle path is invalid.")
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        raise MarketplaceError("Git bundle path must stay inside the repository.")
    return candidate


def discover_git_bundles(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    results: list[tuple[Path, dict[str, Any]]] = []
    count = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name not in {".git", "__pycache__"} and not (Path(current) / name).is_symlink()]
        if MANIFEST_NAME in files:
            path = Path(current) / MANIFEST_NAME
            manifest = load_manifest(path.parent)
            results.append((path.parent, manifest))
        count += len(files)
        if count > MAX_GIT_FILES or len(results) > 200:
            raise MarketplaceError("Git marketplace exceeds discovery limits.")
    return results


def materialize_git(source: dict[str, Any], destination: Path) -> tuple[Path, dict[str, Any], dict[str, str]]:
    source = validate_source_descriptor(source)
    url = source["url"]
    ref = source.get("ref")
    relative = source.get("path", ".")
    clone = destination / "repository"
    _clone_git(url, ref, clone)
    commit = _run_git(["-C", str(clone), "rev-parse", "HEAD"])
    if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
        raise MarketplaceError("Git source returned an invalid commit id.")
    root = _safe_bundle_path(clone, str(relative))
    if not root.is_dir():
        raise MarketplaceError("Git extension bundle path does not exist.")
    if not (root / MANIFEST_NAME).is_file():
        skills = sorted(root.rglob("SKILL.md"))
        if len(skills) != 1 or not skills[0].is_relative_to(root):
            raise MarketplaceError("Git source must contain a HEX manifest or one SKILL.md.")
        manifest = {
            "id": "git." + hashlib.sha256((url + "/" + str(relative)).encode()).hexdigest()[:24],
            "name": root.name.replace("-", " ").title()[:120] or "Git Skill",
            "version": "1.0.0", "description": f"Skill pack from {url}",
            "author": urlsplit(url).hostname or "", "homepage": url, "category": "Skills",
            "permissions": [], "skills": [str(skills[0].relative_to(root))],
            "source": {"kind": "git", "url": url, "path": str(relative)},
        }
        (root / MANIFEST_NAME).write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    manifest = load_manifest(root)
    source_ref = f"{url}#{commit}"
    return root, manifest, {"source_kind": "git", "source_ref": source_ref}


def materialize_source(source: dict[str, Any], destination: Path) -> tuple[Path, dict[str, Any], dict[str, str]]:
    kind = source.get("kind") if isinstance(source, dict) else None
    if kind == "mcp-registry":
        return materialize_registry(source, destination)
    if kind == "git":
        return materialize_git(source, destination)
    raise MarketplaceError("Source must be a local path, mcp-registry, or git source.")


class SourceCatalog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def list(self) -> list[MarketplaceSource]:
        sources = [MarketplaceSource("official", "Official MCP Registry", "mcp-registry", OFFICIAL_REGISTRY_URL)]
        if not self.path.exists():
            return sources
        if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_size > 1024 * 1024:
            raise MarketplaceError("Extension sources file is unsafe or too large.")
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MarketplaceError("Extension sources file is invalid.") from exc
        if (
            not isinstance(value, dict)
            or set(value) != {"version", "sources"}
            or type(value.get("version")) is not int
            or value["version"] != 1
            or not isinstance(value.get("sources"), list)
            or len(value["sources"]) > 100
        ):
            raise MarketplaceError("Extension sources file is invalid.")
        seen: set[str] = set()
        for item in value["sources"]:
            if not isinstance(item, dict) or set(item) != {"id", "name", "kind", "url", "ref"} or item.get("kind") != "git":
                raise MarketplaceError("Only Git marketplace sources can be added.")
            source_id = _clean_text(item.get("id"), 80, required=True)
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", source_id) or source_id == "official" or source_id in seen:
                raise MarketplaceError("Marketplace source id is invalid, reserved, or duplicated.")
            seen.add(source_id)
            sources.append(MarketplaceSource(
                source_id, _clean_text(item.get("name"), 120, required=True), "git",
                validate_public_https_url(
                    str(item.get("url", "")), resolve=False, allow_query=False
                ), validate_git_ref(item.get("ref")),
            ))
        return sources

    def add(self, source_id: str, name: str, url: str, ref: str | None = None) -> list[MarketplaceSource]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", source_id) or source_id == "official":
            raise MarketplaceError("Marketplace source id is invalid or reserved.")
        if any(item.id == source_id for item in self.list()):
            raise MarketplaceError("Marketplace source already exists.")
        current = self.list()
        current.append(MarketplaceSource(source_id, _clean_text(name, 120, required=True), "git", validate_public_https_url(url, allow_query=False), validate_git_ref(ref)))
        self._write(current[1:])
        return current

    def remove(self, source_id: str) -> list[MarketplaceSource]:
        current = self.list()
        if source_id == "official" or not any(item.id == source_id for item in current):
            raise MarketplaceError("Marketplace source does not exist.")
        self._write([item for item in current[1:] if item.id != source_id])
        return self.list()

    def _write(self, sources: list[MarketplaceSource]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "sources": [
            {"id": s.id, "name": s.name, "kind": s.kind, "url": s.url, "ref": s.ref}
            for s in sources
        ]}
        atomic_write_json(self.path, payload)


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise MarketplaceError("Refusing to replace a symbolic-link configuration file.")
    descriptor, temporary = tempfile.mkstemp(prefix=".extensions-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def search_sources(catalog: SourceCatalog, query: str, cursor: str | None = None, limit: int = 30) -> dict[str, Any]:
    query = _clean_text(query, 200)
    entries: list[dict[str, Any]] = []
    next_cursor: str | None = None
    for source in catalog.list():
        if source.kind == "mcp-registry":
            result = RegistryClient(source.url).search(query, cursor=cursor, limit=limit)
            entries.extend(result["entries"])
            next_cursor = result["nextCursor"]
            continue
        if cursor is not None:
            raise MarketplaceError("Git sources support only the first search page.")
        with tempfile.TemporaryDirectory(prefix="hex-marketplace-") as temporary:
            clone = Path(temporary) / "repository"
            _clone_git(source.url, source.ref, clone)
            commit = _run_git(["-C", str(clone), "rev-parse", "HEAD"])
            if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
                raise MarketplaceError("Git source returned an invalid commit id.")
            for root, manifest in discover_git_bundles(clone):
                if query and query.lower() not in json.dumps(manifest, ensure_ascii=True).lower():
                    continue
                relative = str(root.relative_to(clone))
                entry = MarketplaceEntry(
                    id=manifest["id"], name=manifest["name"], description=manifest["description"],
                    version=manifest["version"], author=manifest["author"], homepage=manifest["homepage"],
                    category=manifest["category"], permissions=manifest["permissions"],
                    source={"kind": "git", "url": source.url, "ref": commit, "path": relative},
                    installable=True, updated_at="",
                )
                entries.append(entry.public())
    unique = {entry["id"]: entry for entry in entries}
    return {"entries": list(unique.values())[:MAX_SEARCH_RESULTS], "nextCursor": next_cursor,
            "sources": [{"id": s.id, "name": s.name, "kind": s.kind} for s in catalog.list()]}
