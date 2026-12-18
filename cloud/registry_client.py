"""Signed sparse-index registry access and scan-gated package installation."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from harness_core.storage.cow import is_sensitive_workspace_path

from .auth_client import HexAuthClient
from .updater import ServerKeyring, verify_signed_envelope


class RegistryError(RuntimeError):
    """Registry lookup, signature verification, or installation failed."""


_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_FILES = 4096
_SECRET_QUERY_RE = re.compile(r"(?:api[_-]?key|access[_-]?token|token|signature|secret|password)=", re.I)


def _validate_artifact_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise RegistryError("Signed registry artifact URL is malformed.")
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or _SECRET_QUERY_RE.search(parsed.query)
        or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"})
    ):
        raise RegistryError("Signed registry artifact URL is not allowed.")
    return value


def _artifact_url(base_url: str, value: Any) -> str:
    if isinstance(value, str) and value.startswith("/"):
        value = urllib.parse.urljoin(base_url.rstrip("/") + "/", value)
    if isinstance(value, str) and not urllib.parse.urlsplit(value).scheme:
        path = PurePosixPath(value)
        if (
            not value
            or len(value) > 1024
            or "\\" in value
            or "?" in value
            or "#" in value
            or "\x00" in value
            or path.is_absolute()
            or not path.parts
            or path.parts[0] != "registry"
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise RegistryError("Signed registry artifact path is malformed.")
        value = base_url.rstrip("/") + "/v1/registry/artifacts/" + urllib.parse.quote(
            value, safe="/"
        )
    return _validate_artifact_url(value)


def _safe_relative(name: str) -> str:
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or normalized.startswith("/")
        or path.is_absolute()
        or ".." in path.parts
        or "\x00" in normalized
        or len(normalized) > 1024
    ):
        raise RegistryError("Registry archive contains an unsafe path.")
    return str(path)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        _validate_artifact_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class RegistryClient:
    def __init__(
        self,
        base_url: str,
        *,
        access_token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self.base_url = _validate_artifact_url(base_url).rstrip("/")
        self._token_provider = access_token_provider
        self._client = HexAuthClient(self.base_url)

    def _request(
        self, path: str, body: dict[str, Any] | None = None, *, method: str = "GET"
    ) -> dict[str, Any]:
        token = self._token_provider() if body is not None else None
        if body is not None and not token:
            raise RegistryError("Not signed in to HEX cloud.")
        try:
            result = self._client._request_json(path, body, token, method)
            if not isinstance(result, dict):
                raise RegistryError("Registry returned an invalid response.")
            return result
        except urllib.error.HTTPError as exc:
            raise RegistryError(f"Registry request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RegistryError("Cannot reach the HEX registry.") from None
        except (ValueError, UnicodeError):
            raise RegistryError("Registry returned an invalid response.") from None

    @staticmethod
    def _package_id(value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
            raise RegistryError("Invalid registry package id.")
        return value

    def search(
        self,
        query: str = "",
        *,
        kind: str | None = None,
        tag: str | None = None,
        min_trust: str = "community_scanned",
        include_deprecated: bool = False,
    ) -> list[dict[str, Any]]:
        if len(query) > 256 or (kind and len(kind) > 64) or (tag and len(tag) > 64):
            raise RegistryError("Registry search input is too long.")
        if min_trust not in {"quarantined", "community_scanned", "verified_publisher", "official"}:
            raise RegistryError("Invalid registry trust level.")
        params = {
            "q": query, "min_trust": min_trust,
            "include_deprecated": "true" if include_deprecated else "false",
        }
        if kind:
            params["kind"] = kind
        if tag:
            params["tag"] = tag
        response = self._request("/v1/registry/search?" + urllib.parse.urlencode(params))
        packages = response.get("packages")
        if not isinstance(packages, list) or not all(isinstance(item, dict) for item in packages):
            raise RegistryError("Registry returned an invalid package list.")
        return packages

    def get_package(self, package_id: str) -> dict[str, Any]:
        return self._request(f"/v1/registry/packages/{self._package_id(package_id)}")

    def install_manifest(
        self,
        package_id: str,
        *,
        version: str | None = None,
        installed_components: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        package_id = self._package_id(package_id)
        if version is not None and (not isinstance(version, str) or len(version) > 128):
            raise RegistryError("Invalid registry package version.")
        components = installed_components or {}
        if not isinstance(components, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in components.items()
        ):
            raise RegistryError("Invalid installed component versions.")
        envelope = self._request(
            f"/v1/registry/packages/{package_id}/install-manifest",
            {"version": version, "installed_components": components},
            method="POST",
        )
        try:
            key_document = self._client.fetch_server_pubkey()
            keyring = ServerKeyring.from_document(key_document)
        except (ValueError, TypeError, urllib.error.URLError):
            raise RegistryError("Cannot establish the registry signing identity.") from None
        if not verify_signed_envelope(envelope, keyring):
            raise RegistryError("Registry install manifest signature is invalid.")
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            raise RegistryError("Registry install manifest is malformed.")
        required = {
            "package_id", "kind", "version", "publisher", "artifact_path", "sha256",
            "permissions", "capabilities", "trust_badge", "skillspector_attestation",
        }
        if not required.issubset(payload):
            raise RegistryError("Registry install manifest is incomplete.")
        if payload["package_id"] != package_id or payload["kind"] not in {"skill", "plugin", "tool"}:
            raise RegistryError("Registry install manifest identity mismatch.")
        if version is not None and payload["version"] != version:
            raise RegistryError("Registry install manifest version mismatch.")
        if (
            not isinstance(payload["version"], str)
            or not re.fullmatch(r"[0-9A-Za-z.+-]{1,128}", payload["version"])
            or not isinstance(payload["publisher"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", payload["publisher"])
        ):
            raise RegistryError("Registry install manifest identity is malformed.")
        if payload["trust_badge"] not in {
            "community_scanned", "verified_publisher", "official"
        }:
            raise RegistryError("Registry package is not trusted for installation.")
        attestation = payload["skillspector_attestation"]
        if (
            not isinstance(attestation, dict)
            or attestation.get("decision") not in {"PASS", "ALLOW"}
            or type(attestation.get("risk_score")) is not int
            or not 0 <= attestation["risk_score"] <= 100
            or not isinstance(attestation.get("osv_cves"), list)
            or not all(isinstance(item, str) for item in attestation["osv_cves"])
        ):
            raise RegistryError("Registry package failed its SkillSpector attestation gate.")
        if not isinstance(payload["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", payload["sha256"]):
            raise RegistryError("Registry artifact digest is malformed.")
        if not isinstance(payload["permissions"], list) or len(payload["permissions"]) > 64 or not all(
            isinstance(item, str) and re.fullmatch(r"R[0-4](?::[a-z][a-z0-9_]{0,63})?", item)
            for item in payload["permissions"]
        ):
            raise RegistryError("Registry permission manifest is malformed.")
        for field in ("capabilities", "verify_hooks"):
            values = payload.get(field)
            if not isinstance(values, list) or len(values) > 128 or not all(
                isinstance(item, str) and 0 < len(item) <= 256 and "\x00" not in item
                for item in values
            ):
                raise RegistryError(f"Registry {field} manifest is malformed.")
        _artifact_url(self.base_url, payload["artifact_path"])
        return payload

    def download_artifact(self, manifest: dict[str, Any]) -> bytes:
        url = _artifact_url(self.base_url, manifest.get("artifact_path"))
        expected = manifest.get("sha256")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise RegistryError("Registry artifact digest is malformed.")
        opener = urllib.request.build_opener(_SafeRedirectHandler())
        try:
            with opener.open(url, timeout=20) as response:
                data = response.read(_MAX_ARCHIVE_BYTES + 1)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RegistryError("Cannot download the signed registry artifact.") from None
        if len(data) > _MAX_ARCHIVE_BYTES:
            raise RegistryError("Registry artifact exceeds the size limit.")
        if hashlib.sha256(data).hexdigest() != expected:
            raise RegistryError("Registry artifact digest does not match the signed manifest.")
        return data

    @staticmethod
    def _extract(data: bytes, destination: Path) -> None:
        seen: set[str] = set()
        expanded = 0
        files = 0

        def check_file(name: str, size: int) -> str:
            nonlocal expanded, files
            relative = _safe_relative(name)
            if is_sensitive_workspace_path(relative):
                raise RegistryError("Registry archive contains a credential path.")
            if relative in seen:
                raise RegistryError("Registry archive contains duplicate entries.")
            seen.add(relative)
            if relative == ".":
                return relative
            expanded += max(0, size)
            files += 1
            if expanded > _MAX_EXPANDED_BYTES or files > _MAX_FILES:
                raise RegistryError("Registry archive exceeds expanded resource limits.")
            target = destination.joinpath(*PurePosixPath(relative).parts)
            if not target.resolve().is_relative_to(destination.resolve()):
                raise RegistryError("Registry archive escapes its installation directory.")
            return relative

        try:
            if data.startswith(b"PK\x03\x04"):
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    for info in archive.infolist():
                        relative = check_file(info.filename, info.file_size)
                        mode = info.external_attr >> 16
                        file_type = mode & 0o170000
                        if info.flag_bits & 1 or (
                            mode and file_type not in {0, 0o100000, 0o040000}
                        ):
                            raise RegistryError("Registry archive contains encrypted, linked, or special entries.")
                        target = destination.joinpath(*PurePosixPath(relative).parts)
                        if info.is_dir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with archive.open(info) as source, target.open("xb") as output:
                                shutil.copyfileobj(source, output)
                            target.chmod(0o700 if mode and not info.is_dir() and mode & 0o111 else 0o600)
            else:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
                    for member in archive:
                        relative = check_file(member.name, member.size)
                        if not (member.isreg() or member.isdir()):
                            raise RegistryError("Registry archive contains links or special files.")
                        target = destination.joinpath(*PurePosixPath(relative).parts)
                        if member.isdir():
                            target.mkdir(parents=True, exist_ok=True)
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            source = archive.extractfile(member)
                            if source is None:
                                raise RegistryError("Registry archive member cannot be read.")
                            with source, target.open("xb") as output:
                                shutil.copyfileobj(source, output)
                            target.chmod(0o700 if member.mode & 0o111 else 0o600)
        except RegistryError:
            raise
        except (tarfile.TarError, zipfile.BadZipFile, OSError, EOFError):
            raise RegistryError("Registry artifact is not a safe supported archive.") from None

    def install_package(
        self,
        package_id: str,
        destination: Path | str,
        *,
        version: str | None = None,
        installed_components: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        destination = Path(destination)
        if destination.exists():
            raise RegistryError("Installation destination already exists.")
        manifest = self.install_manifest(
            package_id, version=version, installed_components=installed_components
        )
        data = self.download_artifact(manifest)
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".registry-", dir=destination.parent))
        try:
            self._extract(data, staging)
            entries = list(staging.iterdir())
            bundle_root = staging
            if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
                bundle_root = entries[0]
            scan_report = None
            if manifest["kind"] == "skill" or (bundle_root / "SKILL.md").is_file():
                from harness_core.cognition.skillspector import SkillSpectorScanner

                scan_report = SkillSpectorScanner().scan_bundle(bundle_root)
                if scan_report.gate_decision != "ALLOW":
                    raise RegistryError(f"Local SkillSpector gate: {scan_report.gate_decision}.")
            if destination.exists():
                raise RegistryError("Installation destination already exists.")
            os.rename(staging, destination)
            return {
                **manifest,
                "installed_path": str(destination),
                "local_scan": scan_report.to_dict() if scan_report is not None else None,
            }
        finally:
            shutil.rmtree(staging, ignore_errors=True)
