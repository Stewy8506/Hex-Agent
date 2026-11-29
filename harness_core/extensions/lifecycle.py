"""Install, enable, disable, inspect, and remove extensions."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable

from harness_core.core.models import utcnow_iso
from harness_core.extensions.manifest import (
    ExtensionManifestError,
    discover_skill_files,
    load_manifest,
    manifest_sha256,
)
from harness_core.extensions.secrets import (
    delete_all_secrets,
    missing_required_secrets,
    resolve_server_spec,
    secret_metadata,
)
from harness_core.extensions.store import ExtensionStore

logger = logging.getLogger(__name__)


class ExtensionError(RuntimeError):
    """An extension lifecycle operation failed."""


class ExtensionConflictError(ExtensionError):
    """An extension is already installed."""


class ExtensionRevisionConflict(ExtensionConflictError):
    """The caller's extension revision is stale."""


class ExtensionActivationError(ExtensionError):
    """An extension cannot safely become active."""


class ExtensionManager:
    def __init__(
        self,
        ledger: Any,
        gateway: Any,
        scanner: Any | None = None,
        store: ExtensionStore | None = None,
        transport_factory: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.ledger = ledger
        self.gateway = gateway
        self.scanner = scanner
        self.store = store or ExtensionStore()
        self._transport_factory = transport_factory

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
        extension_id = manifest["id"]
        if self.ledger.get_extension(extension_id) is not None or self.store.exists(extension_id):
            raise ExtensionConflictError(f"Extension '{extension_id}' is already installed.")
        reports: list[tuple[Path, Any]] = []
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
                    "source_kind": "local",
                    "source_ref": str(source),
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
            if self.store.exists(extension_id):
                for skill_id in self.ledger.skill_ids_under_path(
                    self.store.extension_path(extension_id)
                ):
                    self.ledger.set_skill_status(skill_id, "disabled")
            raise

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
