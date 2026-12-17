"""Install, enable, disable, inspect, and remove extensions."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from harness_core.core.models import utcnow_iso
from harness_core.extensions.errors import (
    ExtensionActivationError,
    ExtensionConflictError,
    ExtensionError,
    ExtensionRevisionConflict,
)
from harness_core.extensions.manifest import (
    ExtensionManifestError,
    discover_skill_files,
    load_manifest,
    manifest_sha256,
)
from harness_core.extensions.marketplace import (
    MarketplaceError,
    RegistryClient,
    SourceCatalog,
    atomic_write_json,
    materialize_source,
    search_sources,
    validate_source_descriptor,
)
from harness_core.extensions.secrets import (
    delete_all_secrets,
    missing_required_secrets,
    resolve_server_spec,
    secret_metadata,
)
from harness_core.extensions.store import ExtensionStore

logger = logging.getLogger(__name__)


class ExtensionManager:
    def __init__(
        self,
        ledger: Any,
        gateway: Any,
        scanner: Any | None = None,
        store: ExtensionStore | None = None,
        transport_factory: Callable[[dict[str, Any]], Any] | None = None,
        workspace_root: Path | str | None = None,
    ) -> None:
        self.ledger = ledger
        self.gateway = gateway
        self.scanner = scanner
        self.store = store or ExtensionStore()
        self._transport_factory = transport_factory
        self.workspace_root = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
        self.sources = SourceCatalog(self.workspace_root / ".hex" / "extensions" / "sources.json")

    def _get_scanner(self) -> Any:
        if self.scanner is None:
            from harness_core.cognition.skillspector import SkillSpectorScanner

            self.scanner = SkillSpectorScanner(self.ledger)
        return self.scanner

    @property
    def revision(self) -> str:
        rows = [
            [row["extension_id"], row["enabled"], row["status"], row["manifest_sha256"]]
            for row in self.ledger.list_extensions()
        ]
        payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _check_revision(self, expected_revision: str | None) -> None:
        if expected_revision is not None and expected_revision != self.revision:
            raise ExtensionRevisionConflict("Extension state changed; refresh and retry.")

    def _server_ids(self, extension_id: str, manifest: dict[str, Any]) -> list[str]:
        return [f"ext:{extension_id}:{name}" for name in manifest.get("mcpServers", {})]

    def _read_checked(self, extension_id: str) -> tuple[dict[str, Any], dict[str, Any], Path]:
        record = self.ledger.get_extension(extension_id)
        if record is None:
            raise ExtensionError(f"Extension '{extension_id}' is not installed.")
        manifest, root = self.store.read(extension_id)
        if manifest_sha256(manifest) != record["manifest_sha256"]:
            raise ExtensionActivationError(
                f"Extension '{extension_id}' failed its manifest integrity check."
            )
        return record, manifest, root

    def presentation(self) -> dict[str, list[dict[str, Any]]]:
        themes: list[dict[str, Any]] = []
        cards: list[dict[str, Any]] = []
        for record in self.ledger.list_extensions():
            if not record["enabled"] or record["status"] != "active":
                continue
            extension_id = record["extension_id"]
            try:
                _, manifest, _ = self._read_checked(extension_id)
            except (ExtensionError, ExtensionManifestError, OSError):
                continue
            themes.extend({"extensionId": extension_id, **theme} for theme in manifest["themes"])
            cards.extend({"extensionId": extension_id, **card} for card in manifest["structuredCards"])
        return {"themes": themes, "structuredCards": cards}

    def list(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for record in self.ledger.list_extensions():
            try:
                manifest, _ = self.store.read(record["extension_id"])
            except ExtensionManifestError:
                manifest = record.get("manifest", {})
            skill_ids = self.ledger.skill_ids_under_path(
                self.store.extension_path(record["extension_id"])
            )
            results.append(
                {
                    "id": record["extension_id"],
                    "name": record["name"],
                    "description": record["description"],
                    "version": record["version"],
                    "category": manifest.get("category", "Tools & Automation"),
                    "author": manifest.get("author", ""),
                    "homepage": manifest.get("homepage", ""),
                    "license": manifest.get("license", ""),
                    "permissions": manifest.get("permissions", []),
                    "enabled": record["enabled"],
                    "status": record["status"],
                    "source_kind": record["source_kind"],
                    "source_ref": record["source_ref"],
                    "manifest_sha256": record["manifest_sha256"],
                    "skill_count": len(skill_ids),
                    "server_count": len(manifest.get("mcpServers", {})),
                    "secret_count": len(manifest.get("secrets", [])),
                    "installed_at": record["installed_at"],
                    "updated_at": record["updated_at"],
                }
            )
        return results

    def get(self, extension_id: str) -> dict[str, Any]:
        record, manifest, root = self._read_checked(extension_id)
        skills: list[dict[str, Any]] = []
        for skill in self.ledger.list_skills():
            if Path(skill["disk_path"]).resolve().is_relative_to(root):
                skills.append(
                    {
                        "id": skill["skill_id"],
                        "name": skill["name"],
                        "description": skill.get("description", ""),
                        "status": skill["status"],
                        "risk_class": skill.get("risk_class", "R1"),
                        "bundle_sha256": skill.get("bundle_sha256"),
                        "scan": skill.get("scan"),
                    }
                )
        servers = [
            {
                "name": name,
                "transport": "http" if spec.get("url") else "stdio",
                "registered": f"ext:{extension_id}:{name}" in self.gateway.mcp_servers,
            }
            for name, spec in manifest.get("mcpServers", {}).items()
        ]
        summary = next(item for item in self.list() if item["id"] == extension_id)
        return {
            **summary,
            "manifest": manifest,
            "skills": skills,
            "servers": servers,
            "secrets": secret_metadata(extension_id, manifest),
            "health": self.health(extension_id),
        }

    def install_local(
        self,
        source: Path | str,
        *,
        enable: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        source = Path(source).expanduser().resolve()
        staging, manifest = self.store.stage(source)
        return self._install_staged(
            source, staging, manifest, enable=enable,
            source_kind="local", source_ref=str(source),
        )

    def install_source(
        self,
        source: dict[str, Any],
        *,
        enable: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        source = validate_source_descriptor(source)
        with tempfile.TemporaryDirectory(prefix="hex-extension-source-") as temporary:
            root, manifest, metadata = materialize_source(source, Path(temporary) / "bundle")
            if metadata["source_kind"] == "git":
                manifest["hexSource"] = {
                    "kind": "git", "url": source["url"], "path": str(source.get("path", ".")),
                }
                (root / "hex-extension.json").write_text(
                    json.dumps(manifest, sort_keys=True), encoding="utf-8"
                )
                manifest = load_manifest(root)
            staging, manifest = self.store.stage(root)
            return self._install_staged(
                root, staging, manifest, enable=enable,
                source_kind=metadata["source_kind"], source_ref=metadata["source_ref"],
            )

    def set_workspace_root(self, root: Path | str) -> None:
        self.workspace_root = Path(root).resolve()
        self.sources = SourceCatalog(self.workspace_root / ".hex" / "extensions" / "sources.json")

    def search(self, query: str = "", *, cursor: str | None = None, limit: int = 30) -> dict[str, Any]:
        return search_sources(self.sources, query, cursor, limit)

    def source_list(self) -> list[dict[str, str]]:
        return [
            {"id": source.id, "name": source.name, "kind": source.kind}
            for source in self.sources.list()
        ]

    def source_add(self, source_id: str, name: str, url: str, ref: str | None = None) -> list[dict[str, str]]:
        return [
            {"id": source.id, "name": source.name, "kind": source.kind}
            for source in self.sources.add(source_id, name, url, ref)
        ]

    def source_remove(self, source_id: str) -> list[dict[str, str]]:
        return [
            {"id": source.id, "name": source.name, "kind": source.kind}
            for source in self.sources.remove(source_id)
        ]

    def _install_staged(
        self,
        source: Path,
        staging: Path,
        manifest: dict[str, Any],
        *,
        enable: bool,
        source_kind: str,
        source_ref: str,
    ) -> dict[str, Any]:
        extension_id = manifest["id"]
        if self.ledger.get_extension(extension_id) is not None or self.store.exists(extension_id):
            raise ExtensionConflictError(f"Extension '{extension_id}' is already installed.")
        reports: list[tuple[Path, Any]] = []
        swapped = False
        try:
            scanner = self._get_scanner()
            for skill_file in discover_skill_files(staging, manifest):
                skill_root = skill_file.parent
                report = scanner.scan_bundle(skill_root)
                if report.gate_decision == "QUARANTINE":
                    raise ExtensionActivationError(
                        f"Extension '{extension_id}' was quarantined by SkillSpector."
                    )
                reports.append((skill_root, report))
            root = self.store.atomic_swap(extension_id, staging)
            swapped = True
            for staged_root, report in reports:
                final_root = root / staged_root.relative_to(staging)
                result = scanner.register_scan_report(final_root, report)
                if not enable:
                    self.ledger.set_skill_status(result["skill_id"], "disabled")
            now = utcnow_iso()
            record = self.ledger.upsert_extension(
                {
                    "extension_id": extension_id,
                    "version": manifest["version"],
                    "name": manifest["name"],
                    "description": manifest.get("description", ""),
                    "enabled": False,
                    "status": "candidate",
                    "source_kind": source_kind,
                    "source_ref": source_ref,
                    "manifest_sha256": manifest_sha256(manifest),
                    "manifest": manifest,
                    "installed_at": now,
                    "updated_at": now,
                }
            )
            if enable:
                return self.set_enabled(extension_id, True, approve=True)
            return next(item for item in self.list() if item["id"] == extension_id)
        except Exception:
            if swapped and self.store.exists(extension_id):
                for skill_id in self.ledger.skill_ids_under_path(
                    self.store.extension_path(extension_id)
                ):
                    self.ledger.set_skill_status(skill_id, "disabled")
                self.store.remove(extension_id)
            raise
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

    def set_enabled(
        self,
        extension_id: str,
        enabled: bool,
        *,
        approve: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        record, manifest, root = self._read_checked(extension_id)
        if not enabled:
            return self._disable(extension_id, record, manifest, root)
        if record["enabled"]:
            return next(item for item in self.list() if item["id"] == extension_id)
        if record["status"] == "candidate" and not approve:
            raise ExtensionActivationError(
                f"Extension '{extension_id}' requires explicit approval after review."
            )
        missing = missing_required_secrets(extension_id, manifest)
        if missing:
            raise ExtensionActivationError(
                f"Extension '{extension_id}' is missing secrets: {', '.join(missing)}."
            )

        prior_statuses: dict[str, str] = {}
        try:
            skills_by_path = {
                skill["skill_id"]: skill
                for skill in self.ledger.list_skills()
                if Path(skill["disk_path"]).resolve().is_relative_to(root)
            }
            for skill_id, skill in skills_by_path.items():
                prior_statuses[skill_id] = skill["status"]
                if skill["status"] in {"active", "pinned"}:
                    continue
                scan = skill.get("scan") or {}
                if scan.get("gate_decision") == "QUARANTINE" or skill["status"] == "quarantined":
                    raise ExtensionActivationError(f"Skill '{skill_id}' is quarantined.")
                if scan.get("gate_decision") == "REQUIRE_APPROVAL" and not approve:
                    raise ExtensionActivationError(f"Skill '{skill_id}' requires explicit approval.")
                self.ledger.set_skill_status(skill_id, "active")
                self._get_scanner().verify_skill_runtime_integrity(skill_id)

            if manifest.get("mcpServers"):
                from harness_core.gateway import register_configured_mcp_servers

                specs: dict[str, Any] = {}
                for name, spec in manifest["mcpServers"].items():
                    specs[f"ext:{extension_id}:{name}"] = resolve_server_spec(
                        extension_id, name, spec, manifest, root
                    )
                result = register_configured_mcp_servers(
                    self.gateway,
                    specs,
                    scanner=self._get_scanner(),
                    enforce_scan=True,
                    allow_candidate=approve,
                    transport_factory=self._transport_factory,
                )
                if result["failed"]:
                    raise ExtensionActivationError(
                        f"MCP registration failed: {json.dumps(result['failed'], sort_keys=True)}"
                    )
            updated = dict(record)
            updated.update(enabled=True, status="active", updated_at=utcnow_iso())
            self.ledger.upsert_extension(updated)
            return next(item for item in self.list() if item["id"] == extension_id)
        except Exception:
            for server_id in self._server_ids(extension_id, manifest):
                self.gateway.unregister_mcp_server(server_id)
            for skill_id, status in prior_statuses.items():
                self.ledger.set_skill_status(skill_id, status)
            raise

    def _disable(
        self,
        extension_id: str,
        record: dict[str, Any],
        manifest: dict[str, Any],
        root: Path,
    ) -> dict[str, Any]:
        for server_id in self._server_ids(extension_id, manifest):
            self.gateway.unregister_mcp_server(server_id)
        for skill_id in self.ledger.skill_ids_under_path(root):
            self.ledger.set_skill_status(skill_id, "disabled")
        updated = dict(record)
        updated.update(
            enabled=False,
            status="candidate" if record["status"] == "candidate" else "disabled",
            updated_at=utcnow_iso(),
        )
        self.ledger.upsert_extension(updated)
        return next(item for item in self.list() if item["id"] == extension_id)

    @staticmethod
    def _installed_source(
        manifest: dict[str, Any], *, latest: bool = True, version: str = "latest"
    ) -> dict[str, Any] | None:
        registry = manifest.get("registry")
        if isinstance(registry, dict):
            return {
                "kind": "mcp-registry", "registryUrl": registry.get("url"),
                "serverName": registry.get("serverName"), "version": "latest" if latest else version,
            }
        source = manifest.get("hexSource")
        if isinstance(source, dict) and source.get("kind") == "git":
            return {"kind": "git", "url": source.get("url"), "path": source.get("path", ".")}
        return None

    def check_updates(self) -> dict[str, Any]:
        updates: list[dict[str, Any]] = []
        for record in self.ledger.list_extensions():
            source = self._installed_source(record.get("manifest", {}))
            if source is None:
                continue
            if source["kind"] == "mcp-registry":
                latest = RegistryClient(str(source["registryUrl"])).detail(
                    str(source["serverName"]), "latest"
                )
                latest_hash = manifest_sha256(latest)
                latest_version = latest["version"]
            else:
                with tempfile.TemporaryDirectory(prefix="hex-extension-update-") as temporary:
                    _, latest, metadata = materialize_source(source, Path(temporary) / "bundle")
                    latest["hexSource"] = {"kind": "git", "url": source["url"], "path": str(source.get("path", "."))}
                    latest_hash = manifest_sha256(latest)
                    latest_version = latest["version"]
                    if metadata["source_ref"] == record["source_ref"] and latest_hash == record["manifest_sha256"]:
                        continue
            if latest_hash != record["manifest_sha256"]:
                updates.append({
                    "id": record["extension_id"], "currentVersion": record["version"],
                    "latestVersion": latest_version, "currentSha256": record["manifest_sha256"],
                    "latestSha256": latest_hash,
                })
        return {"updates": updates, "revision": self.revision}

    def update(
        self,
        extension_id: str,
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        record, manifest, _ = self._read_checked(extension_id)
        source = self._installed_source(manifest)
        if source is None:
            raise ExtensionError(f"Extension '{extension_id}' has no updateable remote source.")
        return self._replace_from_source(extension_id, record, source)

    def _replace_from_source(
        self,
        extension_id: str,
        record: dict[str, Any],
        source: dict[str, Any],
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if record["enabled"]:
            self._disable(extension_id, record, record["manifest"], self.store.extension_path(extension_id))
        for skill_id in self.ledger.skill_ids_under_path(self.store.extension_path(extension_id)):
            self.ledger.set_skill_status(skill_id, "disabled")
        target = self.store.extension_path(extension_id)
        previous_skills = [
            skill
            for skill in self.ledger.list_skills()
            if Path(skill["disk_path"]).resolve().is_relative_to(target)
        ]
        previous_revisions = {skill["revision_id"] for skill in previous_skills}
        backup = Path(tempfile.mkdtemp(prefix=".rollback-", dir=self.store.root)) / "extension"
        shutil.copytree(target, backup, symlinks=True)
        swapped = False
        staging: Path | None = None
        source_temporary = tempfile.TemporaryDirectory(prefix="hex-extension-source-")
        try:
            if source.get("kind") == "local":
                root = Path(str(source.get("path", ""))).expanduser().resolve()
                manifest = load_manifest(root)
                metadata = {"source_kind": "local", "source_ref": str(root)}
            else:
                root, manifest, metadata = materialize_source(
                    source, Path(source_temporary.name) / "bundle"
                )
                if metadata["source_kind"] == "git":
                    manifest["hexSource"] = {
                        "kind": "git", "url": source["url"], "path": str(source.get("path", ".")),
                    }
                    (root / "hex-extension.json").write_text(
                        json.dumps(manifest, sort_keys=True), encoding="utf-8"
                    )
                    manifest = load_manifest(root)
            digest = manifest_sha256(manifest)
            if expected_sha256 is not None and digest != expected_sha256:
                raise ExtensionActivationError("Remote extension does not match the lockfile digest.")
            if manifest["id"] != extension_id:
                raise ExtensionActivationError("Remote update changed the extension id.")
            staging, manifest = self.store.stage(root)
            scanner = self._get_scanner()
            reports: list[tuple[Path, Any]] = []
            for skill_file in discover_skill_files(staging, manifest):
                report = scanner.scan_bundle(skill_file.parent)
                if report.gate_decision == "QUARANTINE":
                    raise ExtensionActivationError("Remote update was quarantined by SkillSpector.")
                reports.append((skill_file.parent, report))
            self.store.atomic_swap(extension_id, staging)
            swapped = True
            current_revisions: set[str] = set()
            for staged_root, report in reports:
                final_root = target / staged_root.relative_to(staging)
                result = scanner.register_scan_report(final_root, report)
                current_revisions.add(result["revision_id"])
                self.ledger.set_skill_status(result["skill_id"], "disabled")
            for revision_id in previous_revisions - current_revisions:
                self.ledger.delete_skill_revision(revision_id)
            updated = dict(record)
            updated.update(
                version=manifest["version"], name=manifest["name"],
                description=manifest.get("description", ""), enabled=False, status="candidate",
                source_kind=metadata["source_kind"], source_ref=metadata["source_ref"],
                manifest_sha256=digest, manifest=manifest, updated_at=utcnow_iso(),
            )
            self.ledger.upsert_extension(updated)
            result = next(item for item in self.list() if item["id"] == extension_id)
            shutil.rmtree(backup.parent, ignore_errors=True)
            return result
        except Exception:
            if swapped:
                self.store.remove(extension_id)
                os.replace(backup, target)
            for skill in self.ledger.list_skills():
                if Path(skill["disk_path"]).resolve().is_relative_to(target):
                    self.ledger.delete_skill_revision(skill["revision_id"])
            scanner = self._get_scanner()
            for skill in previous_skills:
                relative = Path(skill["disk_path"]).resolve().relative_to(target)
                restored_root = target / relative
                report = scanner.scan_bundle(restored_root)
                restored = scanner.register_scan_report(restored_root, report)
                self.ledger.set_skill_status(restored["skill_id"], skill["status"])
            if swapped:
                self.ledger.upsert_extension({
                    **record, "enabled": False, "status": "disabled",
                })
            shutil.rmtree(backup.parent, ignore_errors=True)
            raise
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            source_temporary.cleanup()

    @property
    def lockfile_path(self) -> Path:
        return self.workspace_root / ".hex" / "extensions.lock.json"

    def write_lock(self, *, expected_revision: str | None = None) -> dict[str, Any]:
        self._check_revision(expected_revision)
        extensions: dict[str, Any] = {}
        for record in self.ledger.list_extensions():
            source = self._installed_source(
                record.get("manifest", {}), latest=False, version=record["version"]
            )
            if source is None:
                source = {"kind": "local", "path": record["source_ref"]}
            elif source["kind"] == "git" and "#" in record["source_ref"]:
                source["ref"] = record["source_ref"].rsplit("#", 1)[1]
            extensions[record["extension_id"]] = {
                "version": record["version"], "sourceKind": record["source_kind"],
                "sourceRef": record["source_ref"], "manifestSha256": record["manifest_sha256"],
                "enabled": record["enabled"], "source": source,
            }
        payload = {"version": 1, "revision": self.revision, "extensions": extensions}
        atomic_write_json(self.lockfile_path, payload)
        return {"path": str(self.lockfile_path), "revision": self.revision,
                "extensionCount": len(extensions)}

    def read_lock(self) -> dict[str, Any]:
        if not self.lockfile_path.exists():
            return {"version": 1, "revision": "", "extensions": {}}
        if self.lockfile_path.is_symlink() or self.lockfile_path.stat().st_size > 1024 * 1024:
            raise ExtensionError("Extension lockfile is unsafe or too large.")
        try:
            payload = json.loads(self.lockfile_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExtensionError("Extension lockfile is invalid.") from exc
        if not isinstance(payload, dict) or set(payload) != {"version", "revision", "extensions"}:
            raise ExtensionError("Extension lockfile has an unsupported format.")
        if type(payload.get("version")) is not int or payload["version"] != 1:
            raise ExtensionError("Extension lockfile has an unsupported format.")
        if not isinstance(payload.get("revision"), str) or len(payload["revision"]) > 128:
            raise ExtensionError("Extension lockfile has an invalid revision.")
        if not isinstance(payload.get("extensions"), dict) or len(payload["extensions"]) > 500:
            raise ExtensionError("Extension lockfile has an unsupported format.")
        allowed = {"version", "sourceKind", "sourceRef", "manifestSha256", "enabled", "source"}
        for extension_id, item in payload["extensions"].items():
            if not isinstance(extension_id, str) or not isinstance(item, dict) or set(item) != allowed:
                raise ExtensionError("Extension lockfile contains invalid fields.")
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", extension_id):
                raise ExtensionError("Extension lockfile contains an invalid id.")
            digest = item.get("manifestSha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ExtensionError("Extension lockfile contains an invalid digest.")
            if not isinstance(item.get("version"), str) or not re.fullmatch(
                r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", item["version"]
            ):
                raise ExtensionError("Extension lockfile contains an invalid version.")
            if type(item.get("enabled")) is not bool or not isinstance(item.get("sourceRef"), str):
                raise ExtensionError("Extension lockfile entry is invalid.")
            source_kind = item.get("sourceKind")
            if source_kind not in {"local", "git", "registry"}:
                raise ExtensionError("Extension lockfile contains an invalid source kind.")
            try:
                source = validate_source_descriptor(item.get("source"), allow_local=True)
            except MarketplaceError as exc:
                raise ExtensionError("Extension lockfile contains an invalid source.") from exc
            if source["kind"] != {"registry": "mcp-registry"}.get(source_kind, source_kind):
                raise ExtensionError("Extension lockfile source kind does not match its entry.")
            if source_kind == "git":
                if not re.fullmatch(r"[0-9a-f]{40,64}", str(source.get("ref", ""))):
                    raise ExtensionError("Git lockfile sources must pin an exact commit.")
                expected_ref = f"{source['url']}#{source['ref']}"
            elif source_kind == "registry":
                if source["version"] == "latest":
                    raise ExtensionError("Registry lockfile sources must pin an exact version.")
                expected_ref = f"{source['registryUrl']}#{source['serverName']}@{source['version']}"
            else:
                if not Path(source["path"]).is_absolute():
                    raise ExtensionError("Local lockfile sources must use absolute paths.")
                expected_ref = source["path"]
            if item["sourceRef"] != expected_ref or len(item["sourceRef"]) > 8192:
                raise ExtensionError("Extension lockfile source reference is inconsistent.")
        return payload

    def sync_lock(self, *, expected_revision: str | None = None) -> dict[str, Any]:
        self._check_revision(expected_revision)
        payload = self.read_lock()
        installed: list[str] = []
        skipped: list[str] = []
        for extension_id, item in sorted(payload["extensions"].items()):
            record = self.ledger.get_extension(extension_id)
            if record is not None and record["manifest_sha256"] == item["manifestSha256"]:
                skipped.append(extension_id)
                continue
            source = item["source"]
            if record is None:
                if source.get("kind") == "local":
                    self.install_local(str(source.get("path", "")), enable=False)
                else:
                    self.install_source(source, enable=False)
            else:
                self._replace_from_source(extension_id, record, source, expected_sha256=item["manifestSha256"])
            installed.append(extension_id)
        return {"installed": installed, "skipped": skipped, "revision": self.revision}

    def uninstall(
        self,
        extension_id: str,
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        record, manifest, root = self._read_checked(extension_id)
        if record["enabled"]:
            self._disable(extension_id, record, manifest, root)
        failures = delete_all_secrets(extension_id, manifest)
        if failures:
            raise ExtensionError(
                f"Could not remove extension secrets: {', '.join(failures)}."
            )
        self.store.remove(extension_id)
        for skill in self.ledger.list_skills():
            if Path(skill["disk_path"]).resolve().is_relative_to(root):
                self.ledger.delete_skill_revision(skill["revision_id"])
        self.ledger.delete_extension(extension_id)
        return {"id": extension_id, "uninstalled": True}

    def load(self) -> dict[str, list[str]]:
        activated: list[str] = []
        failed: dict[str, list[str]] = {}
        for record in self.ledger.list_extensions():
            if not record["enabled"]:
                continue
            extension_id = record["extension_id"]
            try:
                self._activate_installed(extension_id)
                activated.append(extension_id)
            except Exception as exc:
                failed[extension_id] = [str(exc)]
        return {"activated": activated, "failed": failed}

    def _activate_installed(self, extension_id: str) -> None:
        record, manifest, root = self._read_checked(extension_id)
        if missing_required_secrets(extension_id, manifest):
            raise ExtensionActivationError("Required extension secrets are unavailable.")
        for skill_id in self.ledger.skill_ids_under_path(root):
            self._get_scanner().verify_skill_runtime_integrity(skill_id)
        if manifest.get("mcpServers"):
            from harness_core.gateway import register_configured_mcp_servers

            specs = {
                f"ext:{extension_id}:{name}": resolve_server_spec(
                    extension_id, name, spec, manifest, root
                )
                for name, spec in manifest["mcpServers"].items()
            }
            result = register_configured_mcp_servers(
                self.gateway,
                specs,
                scanner=self._get_scanner(),
                enforce_scan=True,
                allow_candidate=True,
                transport_factory=self._transport_factory,
            )
            if result["failed"]:
                raise ExtensionActivationError(json.dumps(result["failed"], sort_keys=True))

    def skill_roots(self) -> list[Path]:
        return [
            self.store.extension_path(row["extension_id"])
            for row in self.ledger.list_extensions()
            if row["enabled"]
        ]

    def health(self, extension_id: str) -> dict[str, Any]:
        record, manifest, _ = self._read_checked(extension_id)
        missing = missing_required_secrets(extension_id, manifest)
        servers: list[dict[str, Any]] = []
        for name in manifest.get("mcpServers", {}):
            server_id = f"ext:{extension_id}:{name}"
            entry = self.gateway.mcp_servers.get(server_id)
            if not record["enabled"]:
                status = "disabled"
            elif entry is None:
                status = "missing_secret" if missing else "error"
            else:
                status = "ok" if entry["adapter"].initialized else "error"
            servers.append({"name": name, "status": status})
        overall = "disabled" if not record["enabled"] else (
            "missing_secret" if missing else (
                "error" if any(item["status"] == "error" for item in servers) else "ok"
            )
        )
        return {"status": overall, "servers": servers, "missing_secrets": missing}

    def close(self) -> None:
        self.gateway.close()
