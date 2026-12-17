"""ACP project registry, settings/config, provider, extension, MCP, and GC handlers."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harness_core.client.acp_history import (
    _SECRET_TEXT_NAMES,
    CONFIG_TEXT_MAX_LENGTH,
    ACPSession,
    _redact_sensitive_text,
    _sanitize_provider_endpoint,
    _validate_provider_endpoint,
)
from harness_core.core.reasoning_effort import EFFORT_LADDER

from harness_core.config_loader import (
    ConfigParseError,
    parse_config_yaml_text,
    parse_env_file_text,
    update_env_file_atomic,
    write_config_yaml_atomic,
)
from harness_core.tool_policy import (
    ToolPolicy,
    normalize_tool_policy_mode,
    tool_policy_overrides,
    validate_tool_policy_name,
)

logger = logging.getLogger(__name__)

CONFIG_SCHEMA_VERSION = 1
CONFIG_REVISION_CONFLICT = -32001
PROVIDER_CREDENTIAL_MAX_LENGTH = 8192
EXTENSION_CREDENTIAL_MAX_LENGTH = 8192
EXTENSION_REVISION_CONFLICT = -32002
# Standalone MCP servers may not use ':' so ids never collide with the
# extension-owned `ext:<extension-id>:<name>` namespace.
MCP_SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# Header keys for HTTP servers legally contain hyphens (e.g. X-Api-Key),
# so both separators are accepted.
MCP_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
MCP_MAX_ENTRIES = 32
MCP_MAX_COMMAND_PARTS = 32
MCP_TEXT_MAX_LENGTH = 8192


class ConfigRevisionConflict(Exception):
    def __init__(self, expected_revision: str, actual_revision: str) -> None:
        super().__init__("Config changed since it was loaded; reload settings and try again.")
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


# DX3 settings surface: the only config.yaml sections/keys a client may read
# through config/get or write through config/set. Values always live in the
# config file; secrets (API keys, tokens) stay in credentials.env and are
# rejected here by name. Vocabulary notes:
#   - reasoning_effort: canonical ladder from harness_core.core.reasoning_effort
#   - profile: router.py execution profiles (local / offline / hybrid /
#     antigravity_hybrid; "cloud" = never pinned local)
#   - local_model_id: router.py local tier model, exported as HEX_LOCAL_MODEL_ID
#   - compressor_mode: router.py FR-045a modes
#   - web_search.provider: capabilities/web_search.py supported providers
#   - learning.auto_reflect: get_auto_reflect_policy() vocabulary
#   - retention.*: load_retention_config()/GarbageCollector vocabulary; TTL
#     values must parse via storage.gc.parse_ttl_seconds
#   - notifications.*: capabilities/webhooks.py delivery categories consumed
#     by notification_categories()/WebhookNotifier
CONFIG_SCHEMA: dict[str, dict[str, dict[str, Any]]] = {
    "model": {
        "cloud_provider": {"kind": "text", "required": True},
        "cloud_model_id": {"kind": "text", "required": True},
        "local_model_id": {"kind": "text", "required": False},
        "reasoning_effort": {"kind": "choice", "options": list(EFFORT_LADDER)},
        "profile": {
            "kind": "choice",
            "options": ["cloud", "local", "offline", "hybrid", "antigravity_hybrid"],
        },
        "compressor_mode": {"kind": "choice", "options": ["deterministic", "cloud", "local", "off"]},
        "cloud_base_url": {"kind": "text", "required": False},
    },
    "runtime": {
        "max_turns": {"kind": "int", "min": 1, "max": 1000},
    },
    "web_search": {
        "provider": {"kind": "choice", "options": ["auto", "duckduckgo", "tavily", "brave"]},
    },
    "cloud": {
        "base_url": {"kind": "text", "required": False},
    },
    "learning": {
        "auto_reflect": {"kind": "choice", "options": ["cloud_only", "idle", "off"]},
    },
    "retention": {
        "workspace_ttl": {
            "kind": "choice",
            "options": ["24h", "72h", "7d", "14d", "30d"],
        },
        "cas_ttl": {
            "kind": "choice",
            "options": ["24h", "7d", "14d", "30d", "90d"],
        },
        "auto_vacuum": {"kind": "bool"},
    },
    "notifications": {
        "approvals": {"kind": "bool"},
        "alerts": {"kind": "bool"},
    },
}



class ACPConfigToolsMixin:
    """Mixin implementing config, providers, skills, extensions, MCP, models, policy, and GC."""

    # --- Project registry & workspace switching -----------------------------

    def _switch_workspace(self, target_path: Path) -> None:
        resolved = target_path.resolve()
        with self._lock:
            if any(s.running for s in self.sessions.values()):
                raise ValueError("Cannot switch projects while a turn is running.")
            if resolved == self.workspace_root:
                return
            self.workspace_root = resolved
            self.sessions.clear()
            self.pending_approvals.clear()
            self.approval_bridge = None
            self._orchestrator = None
            self._tools_call_task_id = None
            self._tools_call_seq = 0

    @staticmethod
    def _project_initialized(path: Path) -> bool:
        return (path / ".hex" / "config.yaml").is_file()

    def _handle_project_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/list params must be an object")
        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        projects = registry.list_projects()
        return {
            "projects": [p.to_dict() for p in projects],
            "activeWorkspace": str(self.workspace_root),
            "initialized": self._project_initialized(self.workspace_root),
        }

    def _handle_project_add(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/add params must be an object")
        raw_path = params.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path must be a non-empty string")
        target = Path(raw_path).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            raise ValueError(f"Project directory does not exist: {target}")
        raw_name = params.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        switch = bool(params.get("switch", True))

        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        rec = registry.register_project(target, name=name)
        if switch:
            self._switch_workspace(Path(rec.path))
        return {
            "project": rec.to_dict(),
            "activeWorkspace": str(self.workspace_root),
            "initialized": self._project_initialized(self.workspace_root),
        }

    def _handle_project_switch(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/switch params must be an object")
        target = params.get("path") or params.get("id")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("path or id must be a non-empty string")

        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        rec = registry.get_project(target.strip())
        if rec is None:
            candidate = Path(target).expanduser().resolve()
            if not candidate.exists() or not candidate.is_dir():
                raise ValueError(f"Project not found: {target}")
            rec = registry.register_project(candidate)
        else:
            candidate = Path(rec.path).resolve()
            if not candidate.exists() or not candidate.is_dir():
                raise ValueError(f"Project directory does not exist: {candidate}")
            registry.touch_active(candidate)
            rec = registry.get_project(str(candidate)) or rec

        self._switch_workspace(Path(rec.path))
        return {
            "project": rec.to_dict(),
            "activeWorkspace": str(self.workspace_root),
            "initialized": self._project_initialized(self.workspace_root),
        }

    def _handle_project_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("project/remove params must be an object")
        target = params.get("path") or params.get("id")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("path or id must be a non-empty string")

        from harness_core.storage.project_registry import ProjectRegistry

        registry = ProjectRegistry()
        removed = registry.remove_project(target.strip())
        projects = registry.list_projects()
        return {
            "removed": removed is not None,
            "projects": [p.to_dict() for p in projects],
            "activeWorkspace": str(self.workspace_root),
        }

    # --- DX3 settings surface (config/get + config/set) ---------------------

    @staticmethod
    def _camel(key: str) -> str:
        head, *rest = key.split("_")
        return head + "".join(word.capitalize() for word in rest)

    @staticmethod
    def _snake(key: str) -> str:
        return "".join(
            f"_{ch.lower()}" if ch.isupper() else ch for ch in key
        )

    @staticmethod
    def _read_config_snapshot(cfg_file: Path) -> tuple[dict[str, Any], str]:
        try:
            text = cfg_file.read_text(encoding="utf-8") if cfg_file.is_file() else ""
            data = parse_config_yaml_text(text, cfg_file)
        except ConfigParseError as exc:
            raise OSError(f"Config file unreadable; settings unavailable: {exc}") from exc
        revision = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
        return data, revision

    @staticmethod
    def _settings_schema() -> dict[str, Any]:
        fields: dict[str, dict[str, Any]] = {}
        for section, keys in CONFIG_SCHEMA.items():
            for key, spec in keys.items():
                kind = spec["kind"]
                field: dict[str, Any] = {"kind": kind}
                if kind == "choice":
                    field["options"] = list(spec["options"])
                elif kind == "int":
                    field["min"] = spec["min"]
                    field["max"] = spec["max"]
                elif kind == "bool":
                    pass
                else:
                    field["required"] = bool(spec.get("required"))
                    field["maxLength"] = CONFIG_TEXT_MAX_LENGTH
                fields[f"{ACPConfigToolsMixin._camel(section)}.{ACPConfigToolsMixin._camel(key)}"] = field
        return {"version": CONFIG_SCHEMA_VERSION, "fields": fields}

    def _settings_view_from_snapshot(
        self, data: dict[str, Any], revision: str
    ) -> dict[str, Any]:
        """Sanitized settings view: whitelisted keys only, never secrets.

        Wire keys are camelCase (config.yaml stores snake_case; converted at
        this boundary like the DX1 usage payload). Sections with no whitelisted
        keys present in the file are omitted; the client renders those fields
        as "not set" rather than guessing defaults.
        """
        cfg_file = self.config_dir / "config.yaml"

        def jsonable(value: Any) -> Any:
            if isinstance(value, (str, int, float, bool)) or value is None:
                return value
            return str(value)

        view: dict[str, Any] = {}
        for section, keys in CONFIG_SCHEMA.items():
            sec_data = data.get(section)
            sec_data = sec_data if isinstance(sec_data, dict) else {}
            out: dict[str, Any] = {}
            for key, spec in keys.items():
                if key in sec_data:
                    out[self._camel(key)] = jsonable(sec_data[key])
            if out:
                view[self._camel(section)] = out

        options = {
            f"{section}.{self._camel(key)}": list(spec["options"])
            for section, keys in CONFIG_SCHEMA.items()
            for key, spec in keys.items()
            if spec["kind"] == "choice"
        }
        return {
            "path": str(cfg_file),
            "workspace": str(self.workspace_root),
            "dataDir": str(self.workspace_root / ".hex" / "data"),
            "config": view,
            "options": options,
            "schema": self._settings_schema(),
            "revision": revision,
        }

    def _settings_view(self) -> dict[str, Any]:
        with self._config_lock:
            data, revision = self._read_config_snapshot(self.config_dir / "config.yaml")
            return self._settings_view_from_snapshot(data, revision)

    @staticmethod
    def _provider_credential_env_var(spec: Any) -> str | None:
        for env_var in spec.env_vars:
            if env_var.endswith("_API_KEY") or env_var.endswith("_TOKEN"):
                return env_var
        return None

    def _read_credentials_file(self) -> dict[str, str]:
        path = self.config_dir / "credentials.env"
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        return parse_env_file_text(text)

    def _provider_config_snapshot(self) -> dict[str, Any]:
        try:
            data, _ = self._read_config_snapshot(self.config_dir / "config.yaml")
            return data
        except ConfigParseError:
            return {}

    @staticmethod
    def _active_provider_id(config: dict[str, Any]) -> str:
        from harness_core.providers.registry import get_provider_spec

        model = config.get("model") if isinstance(config, dict) else None
        configured = model.get("cloud_provider") if isinstance(model, dict) else None
        provider_id = str(configured or os.getenv("HEX_CLOUD_PROVIDER") or "").strip()
        spec = get_provider_spec(provider_id)
        return spec.id if spec else provider_id.lower()

    def _provider_endpoint_status(
        self,
        spec: Any,
        file_credentials: dict[str, str],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        active = self._active_provider_id(config) == spec.id
        model = config.get("model") if isinstance(config, dict) else None
        model_url = str(model.get("cloud_base_url") or "").strip() if isinstance(model, dict) else ""
        global_url = os.environ.get("HEX_CLOUD_BASE_URL", "").strip()
        if active and model_url:
            return {
                "effectiveBaseUrl": _sanitize_provider_endpoint(model_url),
                "endpointSource": "model_config",
                "endpointEnvVar": None,
                "endpointWritable": False,
            }
        if active and global_url:
            return {
                "effectiveBaseUrl": _sanitize_provider_endpoint(global_url),
                "endpointSource": "provider_environment",
                "endpointEnvVar": "HEX_CLOUD_BASE_URL",
                "endpointWritable": False,
            }
        for env_var in spec.base_url_env_vars:
            file_value = file_credentials.get(env_var, "").strip()
            process_value = os.environ.get(env_var, "").strip()
            value = file_value or process_value
            if value:
                return {
                    "effectiveBaseUrl": _sanitize_provider_endpoint(value),
                    "endpointSource": "credentials_file" if file_value else "provider_environment",
                    "endpointEnvVar": env_var,
                    "endpointWritable": bool(spec.base_url_env_var),
                }
        return {
            "effectiveBaseUrl": _sanitize_provider_endpoint(spec.default_base_url),
            "endpointSource": "default",
            "endpointEnvVar": None,
            "endpointWritable": bool(spec.base_url_env_var),
        }

    def _apply_active_provider_endpoint(self, spec: Any, base_url: str | None = None) -> None:
        router = getattr(self._orchestrator, "router", None)
        provider = getattr(router, "cloud_provider", None)
        provider_id = str(getattr(provider, "provider_id", "") or "")
        if provider_id == "google_antigravity":
            provider_id = "antigravity"
        if provider_id != spec.id or not hasattr(provider, "base_url"):
            return
        resolved = base_url if base_url is not None else spec.resolve_base_url()
        provider.base_url = resolved.rstrip("/")

    def _provider_status(
        self,
        spec: Any,
        file_credentials: dict[str, str],
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        env_var = self._provider_credential_env_var(spec)
        process_value = os.environ.get(env_var, "").strip() if env_var else ""
        file_value = file_credentials.get(env_var, "").strip() if env_var else ""
        if not env_var:
            source = "not_supported"
        elif file_value and (not process_value or process_value == file_value):
            source = "credentials_file"
        elif process_value:
            source = "environment"
        elif file_value:
            source = "credentials_file"
        else:
            source = "none"
        return {
            "id": spec.id,
            "name": spec.name,
            "category": spec.category,
            "requiresApiKey": spec.requires_api_key,
            "credentialEnvVar": env_var,
            "credentialConfigured": bool(process_value or file_value),
            "credentialSource": source,
            "credentialWritable": env_var is not None,
            "baseUrlEnvVar": spec.base_url_env_var or None,
            "defaultBaseUrl": spec.default_base_url,
            **self._provider_endpoint_status(
                spec, file_credentials, config if config is not None else {}
            ),
            "signupUrl": spec.signup_url or None,
            "description": spec.description,
        }

    @staticmethod
    def _provider_from_params(params: Any) -> Any:
        from harness_core.providers.registry import get_provider_spec

        if not isinstance(params, dict):
            raise ValueError("provider params must be an object")
        provider_id = params.get("provider")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider must be a non-empty string")
        spec = get_provider_spec(provider_id)
        if spec is None:
            raise ValueError("unknown provider")
        return spec

    def _extension_runtime(self) -> Any:
        runtime = getattr(self.orchestrator, "extensions", None)
        if runtime is None:
            raise ValueError("The active runtime does not expose extension management.")
        if hasattr(runtime, "set_workspace_root"):
            runtime.set_workspace_root(self.workspace_root)
        return runtime

    @staticmethod
    def _extension_params(params: Any, *, require_id: bool = True) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extension params must be an object")
        if require_id:
            extension_id = params.get("extensionId")
            if not isinstance(extension_id, str) or not extension_id.strip():
                raise ValueError("extensionId must be a non-empty string")
        expected_revision = params.get("expectedRevision")
        if expected_revision is not None and (
            not isinstance(expected_revision, str) or not expected_revision.strip()
        ):
            raise ValueError("expectedRevision must be a non-empty string")
        return params

    def _emit_extensions_changed(self) -> None:
        self._emit({
            "jsonrpc": "2.0",
            "method": "extensions/changed",
            "params": {"revision": self._extension_runtime().revision},
        })

    def _handle_skills_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("skills/list params must be an object")
        ledger = getattr(self.orchestrator, "ledger", None)
        if ledger is None or not hasattr(ledger, "list_skills"):
            raise ValueError("The active runtime does not expose registered skills.")
        runtime = self._extension_runtime()
        extension_id = params.get("extensionId")
        if extension_id is not None and (
            not isinstance(extension_id, str) or not extension_id.strip()
        ):
            raise ValueError("extensionId must be a non-empty string")
        status = params.get("status")
        if status is not None and (not isinstance(status, str) or not status.strip()):
            raise ValueError("status must be a non-empty string")
        extension_roots = {
            row["extension_id"]: runtime.store.extension_path(row["extension_id"]).resolve()
            for row in ledger.list_extensions()
        }
        skills = []
        seen_names: set[str] = set()
        seen_paths: set[Path] = set()
        for skill in ledger.list_skills():
            path = Path(str(skill.get("disk_path") or "")).resolve()
            seen_paths.add(path)
            name = str(skill.get("name") or skill.get("skill_id") or "")
            if name:
                seen_names.add(name.lower())
            if status is not None and skill.get("status") != status:
                continue
            owner = next(
                (item_name for item_name, root in extension_roots.items() if path.is_relative_to(root)),
                None,
            )
            if extension_id is not None and owner != extension_id:
                continue
            skills.append({
                "id": skill["skill_id"],
                "name": name,
                "description": skill.get("description", ""),
                "status": skill.get("status", "candidate"),
                "riskClass": skill.get("risk_class", "R1"),
                "bundleSha256": skill.get("bundle_sha256"),
                "extensionId": owner,
                "category": skill.get("category") or "Extensions",
                "iconSlug": self._skill_icon_slug(name, owner or ""),
                "verified": owner is None,
            })
        if extension_id is None and status in (None, "active"):
            try:
                from harness_core.cognition.skillspector import parse_skill_frontmatter
                from harness_core.resources import bundled_skills_dir

                builtin_dir = bundled_skills_dir()
                if builtin_dir.is_dir():
                    for skill_file in sorted(builtin_dir.rglob("SKILL.md")):
                        skill_root = skill_file.parent.resolve()
                        if skill_root in seen_paths or skill_file.resolve() in seen_paths:
                            continue
                        try:
                            text = skill_file.read_text(encoding="utf-8", errors="replace")
                            fm, _ = parse_skill_frontmatter(text)
                        except OSError:
                            fm = {}
                        name = str(fm.get("name") or skill_file.parent.name).strip()
                        if not name or name.lower() in seen_names:
                            continue
                        seen_names.add(name.lower())
                        desc = " ".join(str(fm.get("description") or "").split())
                        if len(desc) > 280:
                            desc = desc[:279].rstrip() + "…"
                        risk = str(fm.get("risk_class") or "R1").strip() or "R1"
                        rel_parts = skill_file.relative_to(builtin_dir).parts
                        raw_group = rel_parts[0] if len(rel_parts) > 1 else "software-development"
                        category = self._builtin_skill_category(raw_group)
                        skills.append({
                            "id": f"builtin:{name}",
                            "name": name,
                            "description": desc,
                            "status": "active",
                            "riskClass": risk,
                            "bundleSha256": None,
                            "extensionId": None,
                            "category": category,
                            "iconSlug": self._skill_icon_slug(name, raw_group),
                            "verified": True,
                        })
            except Exception as exc:
                logger.debug("Skipping unreadable builtin skill metadata: %s", exc)
        return {"skills": skills, "revision": runtime.revision}

    @staticmethod
    def _builtin_skill_category(folder: str) -> str:
        mapping = {
            "software-development": "Engineering",
            "repo_understanding": "Engineering",
            "github": "Version control",
            "research": "Research",
            "technical_research": "Research",
            "productivity": "Productivity",
            "note-taking": "Docs & Notes",
            "creative": "Creative & Media",
            "media": "Creative & Media",
            "mlops": "ML & Data",
            "apple": "Apple & macOS",
            "email": "Messaging",
            "social-media": "Messaging",
            "smart-home": "Automation",
            "autonomous-ai-agents": "Agents",
        }
        return mapping.get(folder.lower(), "Engineering")

    @staticmethod
    def _skill_icon_slug(name: str, group: str) -> str:
        text = f"{name} {group}".lower()
        if "github" in text or "git" in text or "pr" in text:
            return "github"
        if "debug" in text or "test" in text or "tdd" in text:
            return "testing"
        if "design" in text or "ui" in text or "frontend" in text or "css" in text:
            return "design"
        if "research" in text or "search" in text:
            return "docs"
        if "email" in text or "slack" in text or "social" in text:
            return "messaging"
        if "apple" in text or "mac" in text or "swift" in text:
            return "apple"
        if "ml" in text or "data" in text or "sql" in text:
            return "database"
        if "media" in text or "creative" in text or "video" in text or "image" in text:
            return "media"
        return "skill"

    @staticmethod
    def _extension_wire(extension: dict[str, Any]) -> dict[str, Any]:
        keys = {
            "id": "id",
            "name": "name",
            "description": "description",
            "version": "version",
            "category": "category",
            "author": "author",
            "homepage": "homepage",
            "license": "license",
            "permissions": "permissions",
            "enabled": "enabled",
            "status": "status",
            "source_kind": "sourceKind",
            "source_ref": "sourceRef",
            "manifest_sha256": "manifestSha256",
            "skill_count": "skillCount",
            "server_count": "serverCount",
            "secret_count": "secretCount",
            "installed_at": "installedAt",
            "updated_at": "updatedAt",
            "manifest": "manifest",
            "secrets": "secrets",
            "icon_url": "iconUrl",
            "icon_path": "iconPath",
            "icon_slug": "iconSlug",
            "verified": "verified",
        }
        result = {wire: extension[key] for key, wire in keys.items() if key in extension}
        if "skills" in extension:
            result["skills"] = [
                {
                    "id": skill["id"],
                    "name": skill["name"],
                    "description": skill.get("description", ""),
                    "status": skill.get("status", "candidate"),
                    "riskClass": skill.get("risk_class", "R1"),
                    "bundleSha256": skill.get("bundle_sha256"),
                    "scan": skill.get("scan"),
                }
                for skill in extension["skills"]
            ]
        if "servers" in extension:
            result["servers"] = extension["servers"]
        if "health" in extension:
            health = extension["health"]
            result["health"] = {
                "status": health["status"],
                "servers": health["servers"],
                "missingSecrets": health["missing_secrets"],
            }
        return result

    def _handle_extensions_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/list params must be an object")
        runtime = self._extension_runtime()
        return {
            "extensions": [self._extension_wire(item) for item in runtime.list()],
            "presentation": runtime.presentation(),
            "revision": runtime.revision,
        }

    def _handle_extensions_get(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        return {
            "extension": self._extension_wire(runtime.get(str(params["extensionId"]))),
            "revision": runtime.revision,
        }

    def _handle_extensions_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        enabled = params.get("enabled")
        approve = params.get("approve", False)
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if type(approve) is not bool:
            raise ValueError("approve must be a boolean")
        runtime = self._extension_runtime()
        extension = runtime.set_enabled(
            str(params["extensionId"]),
            enabled,
            approve=approve,
            expected_revision=params.get("expectedRevision"),
        )
        self._emit_extensions_changed()
        return {"extension": self._extension_wire(extension), "revision": runtime.revision}

    def _handle_extensions_install(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params, require_id=False)
        source = params.get("path")
        remote = params.get("source")
        enable = params.get("enable", False)
        if (source is None) == (remote is None):
            raise ValueError("install requires exactly one of path or source")
        if type(enable) is not bool:
            raise ValueError("enable must be a boolean")
        runtime = self._extension_runtime()
        if remote is not None:
            allowed = {"kind", "url", "ref", "path", "registryUrl", "serverName", "version"}
            if not isinstance(remote, dict) or set(remote) - allowed or len(json.dumps(remote)) > 16384:
                raise ValueError("source must be a bounded marketplace source object")
            if enable:
                raise ValueError("Remote extensions install disabled and require separate approval")
            extension = runtime.install_source(
                remote, enable=False, expected_revision=params.get("expectedRevision")
            )
        else:
            if not isinstance(source, str) or not source.strip() or len(source) > 4096:
                raise ValueError("path must be a non-empty local directory path")
            if "\x00" in source:
                raise ValueError("path must be valid")
            extension = runtime.install_local(
                source, enable=enable, expected_revision=params.get("expectedRevision")
            )
        self._emit_extensions_changed()
        return {"extension": self._extension_wire(extension), "revision": runtime.revision}

    def _handle_extensions_search(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/search params must be an object")
        query = params.get("query", "")
        cursor = params.get("cursor")
        limit = params.get("limit", 30)
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("query must be a string of at most 200 characters")
        if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 4096):
            raise ValueError("cursor must be a non-empty bounded string")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be an integer between 1 and 50")
        runtime = self._extension_runtime()
        return {**runtime.search(query, cursor=cursor, limit=limit), "revision": runtime.revision}

    def _handle_extensions_update(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        extension = runtime.update(
            str(params["extensionId"]), expected_revision=params.get("expectedRevision")
        )
        self._emit_extensions_changed()
        return {"extension": self._extension_wire(extension), "revision": runtime.revision}

    def _handle_extensions_updates_check(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/updates/check params must be an object")
        return self._extension_runtime().check_updates()

    def _handle_extensions_sources_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/sources/list params must be an object")
        return {"sources": self._extension_runtime().source_list()}

    def _handle_extensions_sources_add(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/sources/add params must be an object")
        source_id = params.get("id")
        name = params.get("name")
        url = params.get("url")
        ref = params.get("ref")
        if not isinstance(source_id, str) or not isinstance(name, str) or not isinstance(url, str):
            raise ValueError("id, name, and url must be strings")
        if ref is not None and not isinstance(ref, str):
            raise ValueError("ref must be a string")
        return {"sources": self._extension_runtime().source_add(source_id, name, url, ref)}

    def _handle_extensions_sources_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/sources/remove params must be an object")
        source_id = params.get("id")
        if not isinstance(source_id, str) or not source_id:
            raise ValueError("id must be a non-empty string")
        return {"sources": self._extension_runtime().source_remove(source_id)}

    def _handle_extensions_lock(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params, require_id=False)
        return self._extension_runtime().write_lock(expected_revision=params.get("expectedRevision"))

    def _handle_extensions_lock_read(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("extensions/lock/read params must be an object")
        runtime = self._extension_runtime()
        return {**runtime.read_lock(), "path": str(runtime.lockfile_path)}

    def _handle_extensions_lock_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params, require_id=False)
        runtime = self._extension_runtime()
        result = runtime.sync_lock(expected_revision=params.get("expectedRevision"))
        if result["installed"]:
            self._emit_extensions_changed()
        return result

    def _handle_extensions_uninstall(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        result = runtime.uninstall(
            str(params["extensionId"]),
            expected_revision=params.get("expectedRevision"),
        )
        self._emit_extensions_changed()
        return {**result, "revision": runtime.revision}

    def _handle_extensions_health(self, params: dict[str, Any]) -> dict[str, Any]:
        params = self._extension_params(params)
        runtime = self._extension_runtime()
        extension_id = str(params["extensionId"])
        health = runtime.health(extension_id)
        return {
            "extensionId": extension_id,
            "status": health["status"],
            "servers": health["servers"],
            "missingSecrets": health["missing_secrets"],
            "revision": runtime.revision,
        }

    def _handle_extension_credential_set(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.extensions.secrets import set_secret

        params = self._extension_params(params)
        extension_id = str(params["extensionId"])
        key = params.get("key")
        credential = params.get("credential")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty string")
        if not isinstance(credential, str) or not credential:
            raise ValueError("credential must be a non-empty string")
        if len(credential) > EXTENSION_CREDENTIAL_MAX_LENGTH:
            raise ValueError(
                f"credential must be at most {EXTENSION_CREDENTIAL_MAX_LENGTH} characters"
            )
        if any(ord(char) < 32 or ord(char) == 127 for char in credential):
            raise ValueError("credential must not contain control characters")
        runtime = self._extension_runtime()
        detail = runtime.get(extension_id)
        set_secret(extension_id, key, credential, detail["manifest"])
        self._emit_extensions_changed()
        return {
            "extensionId": extension_id,
            "key": key,
            "configured": True,
            "revision": runtime.revision,
        }

    def _handle_extension_credential_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.extensions.secrets import delete_extension_secret

        params = self._extension_params(params)
        extension_id = str(params["extensionId"])
        key = params.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty string")
        runtime = self._extension_runtime()
        detail = runtime.get(extension_id)
        if key not in {item["key"] for item in detail["manifest"].get("secrets", [])}:
            raise ValueError("key is not declared by this extension")
        changed = delete_extension_secret(extension_id, key)
        self._emit_extensions_changed()
        return {
            "extensionId": extension_id,
            "key": key,
            "configured": False,
            "changed": changed,
            "revision": runtime.revision,
        }

    def _handle_providers_list(self, params: dict[str, Any]) -> dict[str, Any]:
        from harness_core.providers.registry import list_providers

        if not isinstance(params, dict):
            raise ValueError("providers/list params must be an object")
        with self._config_lock:
            credentials = self._read_credentials_file()
            config = self._provider_config_snapshot()
            providers = [self._provider_status(spec, credentials, config) for spec in list_providers()]
        return {
            "storage": {
                "path": str(self.config_dir / "credentials.env"),
                "scope": "config_dir",
            },
            "providers": providers,
        }

    def _handle_provider_credential_set(self, params: dict[str, Any]) -> dict[str, Any]:
        spec = self._provider_from_params(params)
        credential = params.get("credential")
        env_var = self._provider_credential_env_var(spec)
        if env_var is None:
            raise ValueError("this provider does not support API key or token credentials")
        if not isinstance(credential, str) or not credential:
            raise ValueError("credential must be a non-empty string")
        if len(credential) > PROVIDER_CREDENTIAL_MAX_LENGTH:
            raise ValueError(
                f"credential must be at most {PROVIDER_CREDENTIAL_MAX_LENGTH} characters"
            )
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in credential):
            raise ValueError("credential must not contain whitespace or control characters")
        if credential[0] in ("'", '"') and credential[-1] == credential[0]:
            raise ValueError("credential must not include wrapping quotes")

        with self._config_lock:
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env", {env_var: credential}
            )
            os.environ[env_var] = credential
            router = getattr(self._orchestrator, "router", None)
            cp = getattr(router, "cloud_provider", None)
            if cp is not None and self._active_provider_id(self._provider_config_snapshot()) == spec.id:
                if hasattr(cp, "api_key"):
                    cp.api_key = credential
                if getattr(cp, "_antigravity_delegate", None) is not None:
                    cp._antigravity_delegate.access_token = credential
            provider = self._provider_status(spec, updated, self._provider_config_snapshot())
        self._invalidate_model_catalog_cache()
        return {"provider": provider, "changed": previous.get(env_var) != credential}

    def _handle_provider_credential_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        spec = self._provider_from_params(params)
        env_var = self._provider_credential_env_var(spec)
        if env_var is None:
            raise ValueError("this provider does not support API key or token credentials")

        with self._config_lock:
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env", {env_var: None}
            )
            if env_var in previous and os.environ.get(env_var) == previous[env_var]:
                os.environ.pop(env_var, None)
            provider = self._provider_status(spec, updated, self._provider_config_snapshot())
        self._invalidate_model_catalog_cache()
        return {"provider": provider, "changed": env_var in previous}

    def _handle_provider_endpoint_set(self, params: dict[str, Any]) -> dict[str, Any]:
        spec = self._provider_from_params(params)
        env_var = spec.base_url_env_var
        if not env_var:
            raise ValueError("this provider does not support endpoint overrides")
        base_url = _validate_provider_endpoint(params.get("baseUrl"))

        with self._config_lock:
            config = self._provider_config_snapshot()
            if self._active_provider_id(config) == spec.id:
                model = config.get("model") if isinstance(config, dict) else None
                model_url = str(model.get("cloud_base_url") or "").strip() if isinstance(model, dict) else ""
                if model_url:
                    raise ValueError("the active model endpoint is managed by model.cloudBaseUrl")
                if os.environ.get("HEX_CLOUD_BASE_URL", "").strip():
                    raise ValueError("the active model endpoint is managed by HEX_CLOUD_BASE_URL")
            previous = self._read_credentials_file()
            updated = update_env_file_atomic(
                self.config_dir / "credentials.env",
                {env_var: base_url or None},
            )
            if base_url:
                os.environ[env_var] = base_url
            elif env_var in previous and os.environ.get(env_var) == previous[env_var]:
                os.environ.pop(env_var, None)
            self._apply_active_provider_endpoint(spec)
            provider = self._provider_status(spec, updated, config)
        self._invalidate_model_catalog_cache()
        return {
            "provider": provider,
            "changed": previous.get(env_var) != base_url,
        }

    def _handle_config_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._settings_view()

    # --- MCP server management (mcp/servers/*) ------------------------------
    #
    # Standalone `mcp_servers` entries live in config.yaml (global seeds,
    # project overrides per server via deep merge). Extension-declared servers
    # use the `ext:<extension-id>:<name>` namespace and are managed through
    # extensions/setEnabled instead. Values are plaintext in config.yaml, so
    # this surface never echoes credentials back for extension-owned secrets.

    def _mcp_config_paths(self) -> tuple[Path, Path]:
        return (
            self.config_dir / "config.yaml",
            self.workspace_root / ".hex" / "config.yaml",
        )

    @staticmethod
    def _read_mcp_scope(cfg_file: Path) -> dict[str, Any]:
        if not cfg_file.is_file():
            return {}
        data = parse_config_yaml_text(cfg_file.read_text(encoding="utf-8"), cfg_file)
        section = data.get("mcp_servers")
        return dict(section) if isinstance(section, dict) else {}

    @staticmethod
    def _merge_mcp_entry(base: Any, override: Any) -> dict[str, Any]:
        merged: dict[str, Any] = dict(base) if isinstance(base, dict) else {}
        if isinstance(override, dict):
            for key, value in override.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
        return merged

    def _mcp_effective_entry(self, server_id: str) -> dict[str, Any] | None:
        global_file, project_file = self._mcp_config_paths()
        try:
            global_entry = self._read_mcp_scope(global_file).get(server_id)
            project_entry = self._read_mcp_scope(project_file).get(server_id)
        except ConfigParseError:
            return None
        if global_entry is None and project_entry is None:
            return None
        return self._merge_mcp_entry(global_entry, project_entry)

    def _mcp_servers_view(self, errors: dict[str, str] | None = None) -> dict[str, Any]:
        global_file, project_file = self._mcp_config_paths()
        try:
            global_servers = self._read_mcp_scope(global_file)
            project_servers = self._read_mcp_scope(project_file)
            revision = "sha256:" + hashlib.sha256(
                (global_file.read_text(encoding="utf-8") if global_file.is_file() else "").encode(
                    "utf-8"
                )
            ).hexdigest()
        except ConfigParseError as exc:
            raise OSError(f"MCP server config unreadable: {exc}") from exc

        gateway = getattr(self._orchestrator, "gateway", None)
        live: dict[str, Any] = (
            gateway.mcp_servers
            if gateway is not None and isinstance(getattr(gateway, "mcp_servers", None), dict)
            else {}
        )
        servers: list[dict[str, Any]] = []
        for server_id in sorted(set(global_servers) | set(project_servers)):
            in_global = server_id in global_servers
            in_project = server_id in project_servers
            entry = self._merge_mcp_entry(
                global_servers.get(server_id), project_servers.get(server_id)
            )
            url = entry.get("url") or entry.get("endpoint_url") or ""
            command = entry.get("command")
            if isinstance(command, str):
                command = [command]
            elif isinstance(command, list):
                command = [str(part) for part in command]
            else:
                command = []
            env_key = "headers" if url else "env"
            raw_env = entry.get(env_key)
            env = (
                {str(key): str(value) for key, value in raw_env.items()}
                if isinstance(raw_env, dict)
                else {}
            )
            cwd = entry.get("cwd")
            live_entry = live.get(server_id)
            prefix = f"{server_id}__"
            tool_ids = []
            if isinstance(live_entry, dict):
                tool_ids = [
                    str(tool)
                    for tool in live_entry.get("tool_ids") or []
                    if isinstance(tool, str) and tool.startswith(prefix)
                ]
            error = (errors or {}).get(server_id)
            summary: dict[str, Any] = {
                "id": server_id,
                "transport": "http" if url else "stdio",
                "command": command,
                "url": str(url),
                "env": env,
                "scope": "both" if in_global and in_project else ("global" if in_global else "project"),
                "registered": isinstance(live_entry, dict),
                "toolCount": len(tool_ids),
                "tools": tool_ids,
            }
            if cwd:
                summary["cwd"] = str(cwd)
            if error:
                summary["error"] = str(error)
            servers.append(summary)
        return {
            "servers": servers,
            "revision": revision,
            "configPath": str(global_file),
            "projectConfigPath": str(project_file),
            "workspace": str(self.workspace_root),
        }

    def _handle_mcp_servers_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("mcp/servers/list params must be an object")
        return self._mcp_servers_view()

    @staticmethod
    def _validate_mcp_id(value: Any, field: str) -> str:
        if not isinstance(value, str) or not MCP_SERVER_ID_RE.match(value):
            raise ValueError(
                f"{field} must be 1-64 letters, digits, '-' or '_' and start with a letter or digit"
            )
        return value

    @staticmethod
    def _validate_mcp_env(value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("env must be a mapping of KEY to value")
        if len(value) > MCP_MAX_ENTRIES:
            raise ValueError(f"env must contain at most {MCP_MAX_ENTRIES} entries")
        normalized: dict[str, str] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not MCP_ENV_KEY_RE.match(key):
                raise ValueError(
                    "env keys must be 1-128 letters, digits, '_' or '-'"
                )
            if not isinstance(item, str):
                raise ValueError(f"env value for {key!r} must be a string")
            if len(item) > MCP_TEXT_MAX_LENGTH:
                raise ValueError(
                    f"env value for {key!r} must be at most {MCP_TEXT_MAX_LENGTH} characters"
                )
            if "\x00" in item:
                raise ValueError(f"env value for {key!r} must not contain NUL")
            normalized[key] = item
        return normalized

    @staticmethod
    def _validate_mcp_url(value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("url must be a string")
        url = value.strip()
        if not url:
            raise ValueError("url must be a non-empty http(s) URL")
        if len(url) > 2048 or "\x00" in url:
            raise ValueError("url must be at most 2048 characters and contain no NUL")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("url must be an absolute http(s) URL")
        if parts.username or parts.password:
            raise ValueError("url must not embed credentials; pass them as headers")
        return url

    def _handle_mcp_servers_save(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("mcp/servers/save params must be an object")
        server_id = self._validate_mcp_id(params.get("id"), "id")
        scope = str(params.get("scope") or "").strip().lower()
        if scope not in ("global", "project"):
            raise ValueError("scope must be 'global' or 'project'")
        transport = str(params.get("transport") or "").strip().lower()
        if transport not in ("stdio", "http"):
            raise ValueError("transport must be 'stdio' or 'http'")
        previous_id = params.get("previousId")
        if previous_id is not None and previous_id != server_id:
            previous_id = self._validate_mcp_id(previous_id, "previousId")
        else:
            previous_id = None
        env = self._validate_mcp_env(params.get("env"))

        entry: dict[str, Any] = {}
        if transport == "stdio":
            command = params.get("command")
            if isinstance(command, str):
                command = [command]
            if not isinstance(command, list) or not command:
                raise ValueError("command must be a non-empty list of strings for stdio servers")
            if len(command) > MCP_MAX_COMMAND_PARTS:
                raise ValueError(
                    f"command must contain at most {MCP_MAX_COMMAND_PARTS} parts"
                )
            parts: list[str] = []
            for part in command:
                if not isinstance(part, str) or not part.strip():
                    raise ValueError("command parts must be non-empty strings")
                if "\x00" in part or len(part) > 2048:
                    raise ValueError("command parts must be at most 2048 characters and contain no NUL")
                parts.append(part)
            entry["command"] = parts
            cwd = params.get("cwd")
            if cwd is not None and cwd != "":
                if not isinstance(cwd, str) or "\x00" in cwd or len(cwd) > 1024:
                    raise ValueError("cwd must be a string of at most 1024 characters")
                entry["cwd"] = cwd
            if env:
                entry["env"] = env
        else:
            entry["url"] = self._validate_mcp_url(params.get("url"))
            if env:
                entry["headers"] = env

        global_file, project_file = self._mcp_config_paths()
        target_file = global_file if scope == "global" else project_file
        with self._config_lock:
            try:
                data = parse_config_yaml_text(
                    target_file.read_text(encoding="utf-8") if target_file.is_file() else "",
                    target_file,
                )
            except ConfigParseError as exc:
                raise OSError(f"Config file unreadable; refusing to write: {exc}") from exc
            servers = data.get("mcp_servers")
            if servers is None:
                servers = {}
            if not isinstance(servers, dict):
                raise ValueError("existing mcp_servers section is not a mapping")
            updated = dict(servers)
            updated[server_id] = entry
            if previous_id:
                updated.pop(previous_id, None)
            data["mcp_servers"] = updated
            write_config_yaml_atomic(target_file, data)

        register_error = None
        gateway = getattr(self._orchestrator, "gateway", None)
        if gateway is not None and hasattr(gateway, "register_mcp_server"):
            if previous_id:
                self._unregister_mcp_server_quietly(gateway, previous_id)
            effective = self._mcp_effective_entry(server_id) or entry
            try:
                from harness_core.gateway import register_configured_mcp_servers

                result = register_configured_mcp_servers(gateway, {server_id: effective})
                register_error = (result.get("failed") or {}).get(server_id)
            except Exception as exc:
                register_error = f"Live registration failed: {exc}"
                logger.warning("MCP server '%s' live registration failed: %s", server_id, exc)
        return self._mcp_servers_view(
            errors={server_id: register_error} if register_error else None
        )

    def _handle_mcp_servers_remove(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("mcp/servers/remove params must be an object")
        server_id = self._validate_mcp_id(params.get("id"), "id")
        global_file, project_file = self._mcp_config_paths()
        with self._config_lock:
            for cfg_file in (global_file, project_file):
                if not cfg_file.is_file():
                    continue
                try:
                    data = parse_config_yaml_text(
                        cfg_file.read_text(encoding="utf-8"), cfg_file
                    )
                except ConfigParseError as exc:
                    raise OSError(
                        f"Config file unreadable; refusing to write: {exc}"
                    ) from exc
                servers = data.get("mcp_servers")
                if not isinstance(servers, dict) or server_id not in servers:
                    continue
                updated = dict(servers)
                updated.pop(server_id, None)
                if updated:
                    data["mcp_servers"] = updated
                else:
                    data.pop("mcp_servers", None)
                write_config_yaml_atomic(cfg_file, data)

        gateway = getattr(self._orchestrator, "gateway", None)
        if gateway is not None:
            self._unregister_mcp_server_quietly(gateway, server_id)
        return self._mcp_servers_view()

    @staticmethod
    def _unregister_mcp_server_quietly(gateway: Any, server_id: str) -> None:
        try:
            gateway.unregister_mcp_server(server_id)
        except Exception as exc:
            logger.warning("MCP server '%s' unregister failed: %s", server_id, exc)

    def _handle_config_get(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._settings_view()

    @staticmethod
    def _validate_setting_value(
        section: str, key: str, spec: dict[str, Any], value: Any
    ) -> Any:
        kind = spec["kind"]
        if kind == "choice":
            if not isinstance(value, str):
                raise ValueError(f"{section}.{key} must be one of: {', '.join(spec['options'])}")
            norm = value.strip().lower()
            if norm not in spec["options"]:
                raise ValueError(f"{section}.{key} must be one of: {', '.join(spec['options'])}")
            return norm
        if kind == "int":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"{section}.{key} must be an integer between {spec['min']} and {spec['max']}"
                )
            iv = int(value)
            if iv != value or iv < spec["min"] or iv > spec["max"]:
                raise ValueError(
                    f"{section}.{key} must be an integer between {spec['min']} and {spec['max']}"
                )
            return iv
        if kind == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                return value.strip().lower() == "true"
            raise ValueError(f"{section}.{key} must be true or false")
        # text
        if not isinstance(value, str):
            raise ValueError(f"{section}.{key} must be a string")
        text = value.strip()
        if spec.get("required") and not text:
            raise ValueError(f"{section}.{key} must be a non-empty string")
        if not spec.get("required") and not text:
            return None  # optional text cleared: remove the key from the file
        if len(text) > CONFIG_TEXT_MAX_LENGTH:
            raise ValueError(
                f"{section}.{key} must be at most {CONFIG_TEXT_MAX_LENGTH} characters"
            )
        if section == "model" and key in ("cloud_base_url", "cloudBaseUrl"):
            return _validate_provider_endpoint(text)
        return text

    def _handle_config_set(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("config/set params must be an object")
        updates = params.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("updates must be a non-empty mapping of section -> {key: value}")
        expected_revision = params.get("expectedRevision")
        if expected_revision is not None and (
            not isinstance(expected_revision, str) or not expected_revision.strip()
        ):
            raise ValueError("expectedRevision must be a non-empty string")

        normalized: dict[str, dict[str, Any]] = {}
        changed: list[str] = []
        for section, sec_updates in updates.items():
            canonical = self._snake(str(section))
            if canonical not in CONFIG_SCHEMA:
                allowed = ", ".join(sorted(CONFIG_SCHEMA))
                raise ValueError(f"Unknown settings section {section!r}; allowed: {allowed}")
            if not isinstance(sec_updates, dict) or not sec_updates:
                raise ValueError(f"Section {section!r} updates must be a non-empty mapping")
            # Accept camelCase wire keys (or their snake_case file spelling).
            keyed: dict[str, tuple[str, dict[str, Any]]] = {
                self._camel(key): (key, spec)
                for key, spec in CONFIG_SCHEMA[canonical].items()
            }
            for key, value in sec_updates.items():
                lowered = str(key).lower()
                if any(marker in lowered for marker in _SECRET_TEXT_NAMES):
                    raise ValueError(
                        f"{section}.{key} looks like a secret; credentials belong in "
                        "credentials.env, never config.yaml"
                    )
                entry = keyed.get(key) or keyed.get(self._snake(str(key)))
                if entry is None:
                    raise ValueError(f"Unknown settings key {section}.{key}")
                file_key, spec = entry
                normalized.setdefault(canonical, {})[file_key] = self._validate_setting_value(
                    section, str(key), spec, value
                )
                changed.append(f"{self._camel(canonical)}.{self._camel(file_key)}")

        cfg_file = self.config_dir / "config.yaml"

        def merge(base: dict[str, Any]) -> dict[str, Any]:
            for section, sec_updates in normalized.items():
                for key, value in sec_updates.items():
                    if value is None:
                        sec = base.get(section)
                        if isinstance(sec, dict):
                            sec.pop(key, None)
                    else:
                        base.setdefault(section, {})[key] = value
            return base

        with self._config_lock:
            merged, revision = self._read_config_snapshot(cfg_file)
            if expected_revision is not None and expected_revision != revision:
                raise ConfigRevisionConflict(expected_revision, revision)
            merge(merged)
            latest, latest_revision = self._read_config_snapshot(cfg_file)
            if latest_revision != revision:
                if expected_revision is not None:
                    raise ConfigRevisionConflict(expected_revision, latest_revision)
                merged = merge(latest)
            write_config_yaml_atomic(cfg_file, merged)
            model_updates = normalized.get("model", {})
            if "cloud_provider" in model_updates:
                prov_val = model_updates["cloud_provider"]
                if prov_val:
                    os.environ["HEX_CLOUD_PROVIDER"] = str(prov_val)
                else:
                    os.environ.pop("HEX_CLOUD_PROVIDER", None)
            if "cloud_model_id" in model_updates:
                mid_val = model_updates["cloud_model_id"]
                if mid_val:
                    os.environ["HEX_CLOUD_MODEL_ID"] = str(mid_val)
                else:
                    os.environ.pop("HEX_CLOUD_MODEL_ID", None)
            if "local_model_id" in model_updates:
                lid_val = model_updates["local_model_id"]
                if lid_val:
                    os.environ["HEX_LOCAL_MODEL_ID"] = str(lid_val)
                else:
                    os.environ.pop("HEX_LOCAL_MODEL_ID", None)
            if "reasoning_effort" in model_updates:
                eff_val = model_updates["reasoning_effort"]
                if eff_val:
                    os.environ["HEX_REASONING_EFFORT"] = str(eff_val)
                else:
                    os.environ.pop("HEX_REASONING_EFFORT", None)
            if "profile" in model_updates:
                prof_val = model_updates["profile"]
                if prof_val:
                    os.environ["HEX_MODEL_PROFILE"] = str(prof_val)
                else:
                    os.environ.pop("HEX_MODEL_PROFILE", None)
            if "compressor_mode" in model_updates:
                comp_val = model_updates["compressor_mode"]
                if comp_val:
                    os.environ["HEX_COMPRESSOR_MODE"] = str(comp_val)
                else:
                    os.environ.pop("HEX_COMPRESSOR_MODE", None)
            if "cloud_provider" in model_updates and "cloud_base_url" not in model_updates:
                os.environ.pop("HEX_CLOUD_BASE_URL", None)
                if isinstance(merged.get("model"), dict):
                    merged["model"].pop("cloud_base_url", None)
                    write_config_yaml_atomic(cfg_file, merged)
            if "cloud_base_url" in model_updates:
                endpoint = model_updates["cloud_base_url"]
                if endpoint:
                    os.environ["HEX_CLOUD_BASE_URL"] = endpoint
                else:
                    os.environ.pop("HEX_CLOUD_BASE_URL", None)
                from harness_core.providers.registry import get_provider_spec

                spec = get_provider_spec(self._active_provider_id(merged))
                if spec is not None:
                    self._apply_active_provider_endpoint(spec, endpoint)

            live_router = getattr(self._orchestrator, "router", None)
            if live_router is not None and model_updates:
                if "profile" in model_updates and model_updates["profile"]:
                    live_router.profile = str(model_updates["profile"])
                if "compressor_mode" in model_updates and model_updates["compressor_mode"]:
                    live_router.compressor_mode = str(model_updates["compressor_mode"])
                if "reasoning_effort" in model_updates:
                    live_router.reasoning_effort = model_updates["reasoning_effort"]
                    cp_obj = getattr(live_router, "cloud_provider", None)
                    if cp_obj is not None and hasattr(cp_obj, "reasoning_effort"):
                        cp_obj.reasoning_effort = model_updates["reasoning_effort"]
                if "cloud_provider" in model_updates or "cloud_base_url" in model_updates:
                    active_prov = self._active_provider_id(merged)
                    target_mid = model_updates.get("cloud_model_id") or getattr(
                        live_router, "cloud_model_id", None
                    )
                    target_url = model_updates.get("cloud_base_url")
                    if active_prov and hasattr(live_router, "switch_cloud_provider"):
                        try:
                            live_router.switch_cloud_provider(
                                active_prov,
                                model_id=str(target_mid) if target_mid else None,
                                base_url=target_url,
                            )
                        except Exception as exc:
                            logger.warning("Live provider switch failed: %s", exc)
                elif "cloud_model_id" in model_updates and model_updates["cloud_model_id"]:
                    live_router.set_active_model(str(model_updates["cloud_model_id"]))
            self._invalidate_model_catalog_cache()
            return {**self._settings_view(), "changed": sorted(changed)}

    def _handle_session_models(self, params: dict[str, Any]) -> dict[str, Any]:
        """B32: live model catalog from the configured providers, never a hardcoded list."""
        from harness_core.providers.cloud_provider import fetch_available_models

        sid = params.get("sessionId") or params.get("session_id", "default")
        with self._lock:
            sess = self.sessions.get(sid)
        router = getattr(self.orchestrator, "router", None)
        cp = getattr(router, "cloud_provider", None)

        provider_type = "antigravity"
        api_key: str | None = None
        if cp is not None:
            if getattr(cp, "provider_id", "") == "google_antigravity":
                api_key = getattr(cp, "access_token", None)
            elif hasattr(cp, "provider_type"):
                pt = cp.provider_type
                provider_type = str(getattr(pt, "value", pt)).lower()
                api_key = getattr(cp, "api_key", None)
        if not provider_type or provider_type == "custom":
            provider_type = (os.getenv("HEX_CLOUD_PROVIDER") or "antigravity").lower()
        provider_label = getattr(cp, "provider_id", None) or provider_type
        disc_base = getattr(cp, "base_url", None) if (cp is not None and provider_type != "antigravity") else None
        active = getattr(router, "cloud_model_id", None) or getattr(sess, "model", None) or ""
        force_refresh = bool(params.get("forceRefresh") or params.get("force_refresh"))
        key_hash = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16] if api_key else ""
        cache_key = (
            str(provider_label),
            str(provider_type),
            str(disc_base or ""),
            key_hash,
            str(getattr(router, "local_model_id", "") or ""),
        )
        if not force_refresh:
            now = time.monotonic()
            with self._model_catalog_lock:
                cached = self._model_catalog_cache.get(cache_key)
                if cached is not None and (now - cached[0]) < self._model_catalog_cache_ttl:
                    payload = cached[1]
                    return {
                        "sessionId": sid,
                        "activeModel": active,
                        "provider": payload["provider"],
                        "models": list(payload["models"]),
                    }

        models: list[dict[str, Any]] = []
        errors: list[str] = []
        try:
            disc_items = (
                fetch_available_models(provider_type, api_key=api_key, base_url=disc_base)
                if disc_base
                else fetch_available_models(provider_type, api_key=api_key)
            )
            for mid, disp in disc_items:
                models.append({
                    "id": mid, "displayName": disp,
                    "provider": provider_label, "isLocal": False,
                })
        except Exception as exc:
            errors.append(f"{provider_label}: {_redact_sensitive_text(exc)}")

        if getattr(router, "local_model_id", None):
            try:
                for mid, disp in fetch_available_models("local"):
                    models.append({
                        "id": mid, "displayName": disp,
                        "provider": "Local", "isLocal": True,
                    })
            except Exception as exc:
                errors.append(f"local: {_redact_sensitive_text(exc)}")

        if not models:
            detail = "; ".join(errors) or (
                "No cloud credentials and no local runtime models found "
                "(Ollama / LM Studio / HuggingFace cache)."
            )
            raise ValueError(f"No models discovered from the configured providers. {detail}")

        if not errors:
            with self._model_catalog_lock:
                self._model_catalog_cache[cache_key] = (
                    time.monotonic(),
                    {"provider": provider_label, "models": list(models)},
                )
        result: dict[str, Any] = {
            "sessionId": sid,
            "activeModel": active,
            "provider": provider_label,
            "models": models,
        }
        if errors:
            result["error"] = "; ".join(errors)
        return result

    def _handle_tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        # Advertise the live authorized registry (built-ins + dynamically
        # registered MCP tools), not the static built-in catalog (B57).
        defs = self.orchestrator.gateway.live_tool_definitions()
        return {"tools": defs}

    @staticmethod
    def _tool_policy_view(
        definitions: list[dict[str, Any]], policy: ToolPolicy, revision: str
    ) -> dict[str, Any]:
        tools: list[dict[str, Any]] = []
        for definition in definitions:
            name = str(definition["name"])
            risk = str(definition.get("risk_class") or "")
            tools.append({
                **definition,
                "policy_mode": policy.mode_for(name, risk),
                "policy_default": policy.is_default(name),
                "policy_writable": risk != "R4",
            })
        return {"tools": tools, "revision": revision}

    def _handle_tools_policy_get(self, params: dict[str, Any]) -> dict[str, Any]:
        gateway = self.orchestrator.gateway
        with self._config_lock:
            config, revision = self._read_config_snapshot(self.config_dir / "config.yaml")
            policy = ToolPolicy(tool_policy_overrides(config))
            gateway.tool_policy = policy
        definitions = gateway.live_tool_definitions()
        return self._tool_policy_view(definitions, policy, revision)

    def _handle_tools_policy_set(self, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("tools/policy/set params must be an object")
        updates = params.get("updates")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("updates must be a non-empty mapping of tool name to mode")
        expected_revision = params.get("expectedRevision")
        if not isinstance(expected_revision, str) or not expected_revision.strip():
            raise ValueError("expectedRevision must be a non-empty string")

        gateway = self.orchestrator.gateway
        definitions = gateway.live_tool_definitions()
        known = {str(definition["name"]): str(definition.get("risk_class") or "") for definition in definitions}
        normalized: dict[str, str] = {}
        for raw_name, raw_mode in updates.items():
            name = validate_tool_policy_name(raw_name)
            if name not in known:
                raise ValueError(f"Unknown tool {name!r}")
            if known[name] == "R4":
                raise ValueError(f"Tool {name!r} is R4 and its deny policy cannot be changed")
            normalized[name] = normalize_tool_policy_mode(raw_mode)

        cfg_file = self.config_dir / "config.yaml"
        with self._config_lock:
            merged, revision = self._read_config_snapshot(cfg_file)
            if expected_revision != revision:
                raise ConfigRevisionConflict(expected_revision, revision)
            tools = merged.get("tools")
            if tools is None:
                tools = {}
            if not isinstance(tools, dict):
                raise ValueError("tools config must be a mapping")
            raw_policy = tools.get("policy")
            if raw_policy is None:
                raw_policy = {}
            if not isinstance(raw_policy, dict):
                raise ValueError("tools.policy must be a mapping of tool name to mode")
            policy = dict(raw_policy)
            changed: list[str] = []
            for name, mode in normalized.items():
                stored = None if mode == "default" else mode
                if raw_policy.get(name) != stored:
                    changed.append(name)
                if stored is None:
                    policy.pop(name, None)
                else:
                    policy[name] = stored
            if policy:
                tools["policy"] = policy
            else:
                tools.pop("policy", None)
            if tools:
                merged["tools"] = tools
            else:
                merged.pop("tools", None)

            latest, latest_revision = self._read_config_snapshot(cfg_file)
            if latest_revision != revision:
                raise ConfigRevisionConflict(expected_revision, latest_revision)
            if changed:
                write_config_yaml_atomic(cfg_file, merged)
                _, written_revision = self._read_config_snapshot(cfg_file)
            else:
                written_revision = revision
            effective = ToolPolicy(tool_policy_overrides(merged))
            gateway.tool_policy = effective

        return {
            **self._tool_policy_view(gateway.live_tool_definitions(), effective, written_revision),
            "changed": sorted(changed),
        }

    def _handle_gc_preview(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read-only dry-run retention sweep: reports what a cleanup would
        reclaim. Never deletes, vacuums, or materializes a runtime."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/gcPreview params must be an object")
        gc = self._resolve_gc()
        report = gc.run_sweep(dry_run=True)
        data = report.to_dict()
        return {
            "dryRun": True,
            "totalBytesReclaimed": int(data["total_bytes_reclaimed"]),
            "totalReclaimedHuman": str(data["total_reclaimed_human"]),
            "workspacesDeleted": int(data["workspaces_deleted"]),
            "workspacesBytes": int(data["workspaces_bytes"]),
            "snapshotsDeleted": int(data["snapshots_deleted"]),
            "snapshotsBytes": int(data["snapshots_bytes"]),
            "casBlobsDeleted": int(data["cas_blobs_deleted"]),
            "casBytes": int(data["cas_bytes"]),
            "vacuumMode": str(data["vacuum_mode"]),
            "durationMs": int(data["duration_ms"]),
            "errors": [str(error) for error in data["errors"]],
        }

    def _resolve_gc(self) -> Any:
        live = self._orchestrator
        gc = getattr(live, "gc", None) if live is not None else None
        if gc is None:
            from harness_core.storage.gc import GarbageCollector

            gc = GarbageCollector(
                self.workspace_root / ".hex" / "data",
                ledger=getattr(live, "ledger", None),
                workspace_root=self.workspace_root,
            )
        return gc

    def _handle_gc_run(self, params: dict[str, Any]) -> dict[str, Any]:
        """Execute retention garbage collection sweep when explicitly confirmed."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/gcRun params must be an object")
        if params.get("confirm") is not True:
            raise ValueError("maintenance/gcRun requires confirm=true")
        gc = self._resolve_gc()
        full_vacuum = bool(params.get("fullVacuum", False))
        report = gc.run_sweep(dry_run=False, full_vacuum=full_vacuum)
        data = report.to_dict()
        return {
            "dryRun": False,
            "totalBytesReclaimed": int(data["total_bytes_reclaimed"]),
            "totalReclaimedHuman": str(data["total_reclaimed_human"]),
            "workspacesDeleted": int(data["workspaces_deleted"]),
            "workspacesBytes": int(data["workspaces_bytes"]),
            "snapshotsDeleted": int(data["snapshots_deleted"]),
            "snapshotsBytes": int(data["snapshots_bytes"]),
            "casBlobsDeleted": int(data["cas_blobs_deleted"]),
            "casBytes": int(data["cas_bytes"]),
            "vacuumMode": str(data["vacuum_mode"]),
            "durationMs": int(data["duration_ms"]),
            "errors": [str(error) for error in data["errors"]],
        }

    def _handle_storage_breakdown(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return disk breakdown for `.hex/data` and active workspace build caches."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/storageBreakdown params must be an object")
        from harness_core.storage.maintenance import inspect_storage_and_caches

        ws_raw = params.get("workspaceRoot") or params.get("workspace_root")
        ws = Path(str(ws_raw)).resolve() if ws_raw else self.workspace_root
        gc = self._resolve_gc()
        return inspect_storage_and_caches(gc.data_dir, ws)

    def _handle_clean_artifacts(self, params: dict[str, Any]) -> dict[str, Any]:
        """Preview or safely delete derived build caches inside the workspace."""
        if not isinstance(params, dict):
            raise ValueError("maintenance/cleanArtifacts params must be an object")
        dry_run = bool(params.get("dryRun", True))
        confirm = bool(params.get("confirm", False))
        if not dry_run and not confirm:
            raise ValueError("maintenance/cleanArtifacts requires confirm=true when dryRun=false")
        ws_raw = params.get("workspaceRoot") or params.get("workspace_root")
        ws = Path(str(ws_raw)).resolve() if ws_raw else self.workspace_root
        targets_raw = params.get("targets") or []
        if not isinstance(targets_raw, list):
            raise ValueError("maintenance/cleanArtifacts targets must be a list")
        force = bool(params.get("force", False))

        from harness_core.storage.maintenance import clean_build_artifacts

        return clean_build_artifacts(
            ws,
            targets=[str(t) for t in targets_raw if str(t).strip()] or None,
            dry_run=dry_run,
            force=force,
        )

