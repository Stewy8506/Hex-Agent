"""Universal Environment & Configuration Loader for HEX.

Discovers, parses, and injects credentials from:
1. Local repository workspace (`./.hex/credentials.env`, `./.hex/config.yaml`)
2. Global operator home directory (`~/.hex/credentials.env`, `~/.hex/config.yaml`)

Ensures all model tokens, API keys, web search settings, and messaging configs
are populated into `os.environ` before any orchestrator or CLI command executes.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

_managed_environment: dict[str, str] = {}

# Model selection has a different scope from credentials.  A project may keep
# its own API credentials, but it must explicitly opt in before its selection
# can replace the operator's global model choice.
_MODEL_SELECTION_ENV_KEYS = {
    "HEX_MODEL_PROFILE",
    "HEX_CLOUD_PROVIDER",
    "HEX_CLOUD_MODEL_ID",
    "HEX_LOCAL_MODEL_ID",
    "HEX_COMPRESSOR_MODE",
    "HEX_REASONING_EFFORT",
}

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None  # type: ignore


class ConfigParseError(ValueError):
    """Raised when a configuration file cannot be parsed into a typed mapping.

    Carries the file path and (when available) the YAML error location so the
    operator gets an actionable message instead of a silently empty config.
    """

    def __init__(self, path: Path | str, message: str) -> None:
        self.path = str(path)
        super().__init__(f"{self.path}: {message}")


def parse_env_file_text(content: str) -> dict[str, str]:
    """Parse one .env snapshot into key-value pairs."""
    env_vars: dict[str, str] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            # Strip wrapping quotes if present
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            if key:
                env_vars[key] = val
    return env_vars


def parse_env_file(file_path: Path) -> dict[str, str]:
    """Parse a .env formatted file into key-value pairs."""
    if not file_path.is_file():
        return {}
    try:
        return parse_env_file_text(file_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def update_env_file_atomic(
    file_path: Path, updates: dict[str, str | None]
) -> dict[str, str]:
    """Atomically patch selected .env keys while preserving unrelated lines."""
    if not updates:
        return parse_env_file(file_path)

    original = file_path.read_text(encoding="utf-8") if file_path.is_file() else ""
    output: list[str] = []
    pending = dict(updates)
    written: set[str] = set()
    assignment = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

    for line in original.splitlines(keepends=True):
        match = assignment.match(line.strip())
        key = match.group(1) if match else ""
        if key not in updates:
            output.append(line)
            continue
        if key in written:
            continue
        written.add(key)
        value = updates[key]
        if value is not None:
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            output.append(f"{key}={value}{ending}")

    remaining = {key: value for key, value in pending.items() if key not in written}
    if any(value is not None for value in remaining.values()):
        if output and not output[-1].endswith(("\n", "\r")):
            output[-1] += "\n"
        output.extend(
            f"{key}={value}\n" for key, value in remaining.items() if value is not None
        )

    rendered = "".join(output)
    if rendered != original:
        write_config_text_atomic(file_path, rendered)
    if file_path.is_file():
        file_path.chmod(0o600)
    return parse_env_file_text(rendered)


def parse_config_yaml_text(text: str, file_path: Path | str) -> dict[str, Any]:
    """Parse one config snapshot so validation and revision hashing stay aligned."""
    if yaml is None:
        raise ConfigParseError(
            file_path,
            "PyYAML is required to parse configuration but is not installed. "
            "Reinstall HEX (pip install -e .) or run: pip install 'pyyaml>=6.0'",
        )
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        location = ""
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            location = f" (line {mark.line + 1}, column {mark.column + 1})"
        problem = getattr(exc, "problem", None) or str(exc)
        raise ConfigParseError(file_path, f"invalid YAML{location}: {problem}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigParseError(
            file_path,
            f"configuration must be a YAML mapping, got {type(data).__name__}",
        )
    return data


def parse_config_yaml(file_path: Path) -> dict[str, Any]:
    """Parse a config.yaml into typed values using PyYAML (a declared dependency).

    Returns {} only when the file does not exist. Malformed YAML or a
    non-mapping document raises ConfigParseError with an actionable message;
    configuration failures are never silently reduced to an empty config.
    """
    if not file_path.is_file():
        return {}
    return parse_config_yaml_text(file_path.read_text(encoding="utf-8"), file_path)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override into base; override wins on scalar conflicts."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_mcp_servers_config(
    config_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Read the ``mcp_servers`` mapping from global and project config.yaml (B57).

    Global (``~/.hex/config.yaml``) provides defaults; the project
    (``<workspace>/.hex/config.yaml``) overrides per server via deep merge. Returns
    ``{}`` when no MCP servers are configured, so startup registration is a no-op by
    default. Malformed files are skipped with a warning rather than aborting startup.
    """
    global_dir = config_dir or (Path.home() / ".hex")
    local_dir = (workspace_root or Path.cwd()) / ".hex"
    merged: dict[str, Any] = {}
    for cfg_file in (global_dir / "config.yaml", local_dir / "config.yaml"):
        if not cfg_file.is_file():
            continue
        try:
            cfg_data = parse_config_yaml(cfg_file)
        except ConfigParseError as exc:
            print(f"[hex] WARNING: skipping malformed config: {exc}", file=sys.stderr)
            continue
        section = cfg_data.get("mcp_servers")
        if isinstance(section, dict):
            merged = _deep_merge(merged, section)
    return merged


def write_config_text_atomic(file_path: Path, text: str) -> None:
    """Atomically replace a config file: temp file in the same directory + os.replace."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(file_path.parent), prefix=f".{file_path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, file_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_config_yaml_atomic(file_path: Path, data: dict[str, Any], *, header: str | None = None) -> None:
    """Render a typed mapping as YAML and atomically replace the config file."""
    if yaml is None:
        raise ConfigParseError(file_path, "PyYAML is required to write configuration but is not installed")
    rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    if header:
        rendered = header.rstrip("\n") + "\n" + rendered
    write_config_text_atomic(file_path, rendered)


def update_config_yaml(
    file_path: Path, updates: dict[str, Any], *, header: str | None = None
) -> dict[str, Any]:
    """Deep-merge updates into an existing config and write it atomically.

    Refuses to write when the existing file cannot be parsed, so a failed read
    can never erase user settings. Unrelated sections are preserved.
    """
    existing = parse_config_yaml(file_path)
    merged = _deep_merge(existing, updates)
    write_config_yaml_atomic(file_path, merged, header=header)
    return merged


def update_config_yaml_model(
    config_path: Path,
    *,
    cloud_provider: str,
    cloud_model_id: str,
    profile: str,
    cloud_base_url: str | None = None,
    project_override: bool = False,
    reasoning_effort: str | None = None,
) -> bool:
    """Safely patch the model section in config.yaml, preserving comments and unrelated sections."""
    try:
        def _clean_val(v: str) -> str:
            return v.strip(' \t\n\r"\'\\')

        import yaml as _yaml

        if config_path.is_file():
            content = config_path.read_text(encoding="utf-8")
            # Refuse to patch a document we cannot read, or whose model section
            # is not a block mapping (patching would create duplicate keys).
            try:
                original = _yaml.safe_load(content)
            except _yaml.YAMLError:
                return False
            if original is not None and not isinstance(original, dict):
                return False
            if isinstance(original, dict) and "model" in original and not isinstance(original["model"], dict):
                return False
        else:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            content = "# HEX Project Configuration\nmodel:\n"

        header = re.search(r"(?m)^model:\s*(?:#.*)?$", content)
        if not header:
            content = content.rstrip() + "\nmodel:\n"
            header = re.search(r"(?m)^model:\s*(?:#.*)?$", content)
        assert header is not None
        next_section = re.search(r"(?m)^[^ \t#][^\n]*:\s*(?:#.*)?$", content[header.end():])
        block_end = header.end() + next_section.start() if next_section else len(content)
        block = content[header.end():block_end]

        def _set_field(block_text: str, name: str, value: str) -> str:
            pattern = rf"(?m)^(  {re.escape(name)}:\s*)[^\n]*$"
            if re.search(pattern, block_text):
                return re.sub(pattern, rf'\g<1>{value}', block_text)
            return block_text.rstrip("\n") + f"\n  {name}: {value}\n"

        block = _set_field(block, "cloud_provider", f'"{_clean_val(cloud_provider)}"')
        block = _set_field(block, "cloud_model_id", f'"{_clean_val(cloud_model_id)}"')
        block = _set_field(block, "profile", f'"{_clean_val(profile)}"')
        if reasoning_effort is not None:
            if reasoning_effort.strip():
                block = _set_field(block, "reasoning_effort", f'"{_clean_val(reasoning_effort)}"')
            else:
                pattern = r"(?m)^  reasoning_effort:\s*[^\n]*\n?"
                block = re.sub(pattern, "", block)
        if cloud_base_url is not None:
            if cloud_base_url.strip():
                block = _set_field(block, "cloud_base_url", f'"{_clean_val(cloud_base_url)}"')
            else:
                pattern = r"(?m)^  cloud_base_url:\s*[^\n]*\n?"
                block = re.sub(pattern, "", block)
        if project_override:
            block = _set_field(block, "project_override", "true")
        content = content[:header.end()] + block + content[block_end:]
        # Validate the patched document before touching the file: a failed
        # patch must never leave a corrupted config behind.
        import yaml as _yaml

        parsed = _yaml.safe_load(content)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("model"), dict):
            return False
        write_config_text_atomic(config_path, content)
        return True
    except Exception:
        return False


def load_hex_environment(
    config_dir: Path | None = None,
    workspace_root: Path | None = None,
    *,
    override: bool = False,
    reset_managed: bool = False,
) -> dict[str, str]:
    """Load ~/.hex/credentials.env and config.yaml into os.environ.

    Returns:
        Dictionary of all loaded environment variables.
    """
    global _managed_environment
    if reset_managed:
        for key, value in _managed_environment.items():
            if os.environ.get(key) == value:
                os.environ.pop(key, None)
        _managed_environment = {}

    discovered: dict[str, str] = {}
    global_dir = config_dir or (Path.home() / ".hex")
    local_dir = (workspace_root or Path.cwd()) / ".hex"

    def _project_model_override_enabled(section: dict[str, Any]) -> bool:
        return section.get("project_override") is True or str(section.get("project_override", "")).lower() == "true"

    # Credentials are kept separate from model selection.  Older installs wrote
    # selected-model fields into credentials.env too, creating two competing
    # sources of truth (and letting an old value win at startup).
    candidate_env_files = [
        global_dir / "credentials.env",
        local_dir / "credentials.env",
    ]

    for env_file in candidate_env_files:
        if env_file.is_file():
            parsed = parse_env_file(env_file)
            # Preserve real credentials, but always ignore legacy selection
            # fields here. config.yaml is the single source of truth for model
            # choice; a project config needs project_override: true to take
            # precedence over the global config.
            parsed = {k: v for k, v in parsed.items() if k not in _MODEL_SELECTION_ENV_KEYS}
            for k, v in parsed.items():
                val = v.strip()
                # An empty value in a candidate file should never overwrite a valid non-empty value
                if val:
                    discovered[k] = val

    # Apply discovered variables to os.environ
    for k, v in discovered.items():
        if v.strip() and (override or k not in os.environ or not os.environ[k].strip()):
            os.environ[k] = v

    # Also extract default provider / model from config.yaml if not set in environment or env files
    candidate_config_files = [
        global_dir / "config.yaml",
        local_dir / "config.yaml",
    ]
    cfg_props: dict[str, str] = {}
    for cfg_file in candidate_config_files:
        if cfg_file.is_file():
            try:
                cfg_data = parse_config_yaml(cfg_file)
            except ConfigParseError as exc:
                print(f"[hex] WARNING: skipping malformed config: {exc}", file=sys.stderr)
                continue
            model_section = cfg_data.get("model") or cfg_data.get("models") or {}
            if isinstance(model_section, dict):
                is_project_file = cfg_file == local_dir / "config.yaml" and local_dir != global_dir
                # A project inherits global model settings unless it deliberately
                # opts in. This prevents generated/stale project configs from
                # silently defeating the operator's global model choice.
                use_model_section = not is_project_file or _project_model_override_enabled(model_section)
                if use_model_section:
                    if model_section.get("profile"):
                        cfg_props["HEX_MODEL_PROFILE"] = str(model_section["profile"])
                    if model_section.get("cloud_provider"):
                        cfg_props["HEX_CLOUD_PROVIDER"] = str(model_section["cloud_provider"])
                    if model_section.get("cloud_model_id"):
                        cfg_props["HEX_CLOUD_MODEL_ID"] = str(model_section["cloud_model_id"])
                    if model_section.get("local_model_id"):
                        cfg_props["HEX_LOCAL_MODEL_ID"] = str(model_section["local_model_id"])
                    if model_section.get("compressor_mode"):
                        cfg_props["HEX_COMPRESSOR_MODE"] = str(model_section["compressor_mode"])
                    if model_section.get("cloud_base_url"):
                        cfg_props["HEX_CLOUD_BASE_URL"] = str(model_section["cloud_base_url"])
                    if model_section.get("reasoning_effort"):
                        cfg_props["HEX_REASONING_EFFORT"] = str(model_section["reasoning_effort"]).strip().lower()
                    elif "HEX_REASONING_EFFORT" not in cfg_props and "HEX_REASONING_EFFORT" not in os.environ:
                        try:
                            from harness_core.core.reasoning_effort import resolve_reasoning_effort
                            m_prov = str(model_section.get("cloud_provider") or cfg_props.get("HEX_CLOUD_PROVIDER") or "")
                            m_id = str(model_section.get("cloud_model_id") or cfg_props.get("HEX_CLOUD_MODEL_ID") or "")
                            cfg_props["HEX_REASONING_EFFORT"] = resolve_reasoning_effort(m_prov, m_id)
                        except Exception:
                            pass
                    cfg_props["HEX_MODEL_SOURCE"] = "project override" if is_project_file else "global default"

            web_search_section = cfg_data.get("web_search", {})
            if isinstance(web_search_section, dict):
                if web_search_section.get("provider"):
                    cfg_props["HEX_WEB_SEARCH_PROVIDER"] = str(web_search_section["provider"])

            learning_section = cfg_data.get("learning", {})
            if isinstance(learning_section, dict):
                if "auto_reflect" in learning_section:
                    raw_ar = learning_section["auto_reflect"]
                    if raw_ar is False or str(raw_ar).strip().lower() in ("off", "false", "no", "disabled", "0"):
                        cfg_props["HEX_AUTO_REFLECT"] = "off"
                    else:
                        cfg_props["HEX_AUTO_REFLECT"] = str(raw_ar).strip().lower()

            cloud_section = cfg_data.get("cloud", {})
            if isinstance(cloud_section, dict):
                if cloud_section.get("base_url"):
                    cfg_props["HEX_BACKEND_URL"] = str(cloud_section["base_url"]).strip().rstrip("/")
                if cloud_section.get("channel"):
                    cfg_props["HEX_CLOUD_CHANNEL"] = str(cloud_section["channel"]).strip().lower()
                if cloud_section.get("profile"):
                    cfg_props["HEX_CLOUD_PROFILE"] = str(cloud_section["profile"])
                if cloud_section.get("tier"):
                    cfg_props["HEX_CLOUD_TIER"] = str(cloud_section["tier"]).strip().lower()
                if "beta_opt_in" in cloud_section:
                    raw_beta = cloud_section["beta_opt_in"]
                    cfg_props["HEX_CLOUD_BETA_OPT_IN"] = (
                        "true"
                        if raw_beta is True or str(raw_beta).strip().lower() in ("true", "1", "yes", "on")
                        else "false"
                    )
                if "telemetry_opt_in" in cloud_section:
                    raw_telemetry = cloud_section["telemetry_opt_in"]
                    cfg_props["HEX_TELEMETRY_ENABLED"] = (
                        "true"
                        if raw_telemetry is True or str(raw_telemetry).strip().lower() in ("true", "1", "yes", "on")
                        else "false"
                    )

    for k, v in cfg_props.items():
        if override or k not in os.environ or not os.environ[k].strip():
            os.environ[k] = v

    for k, v in {**discovered, **cfg_props}.items():
        if os.environ.get(k) == v:
            _managed_environment[k] = v

    return discovered


def has_active_credentials(config_dir: Path | None = None) -> bool:
    """Check if any model provider or credential is valid and active."""
    # Ensure env is hydrated first
    load_hex_environment(config_dir=config_dir, workspace_root=config_dir if config_dir else None)

    # 1. Check all provider environment keys
    try:
        from .providers.registry import get_all_provider_env_vars
        for env_var in get_all_provider_env_vars():
            if os.environ.get(env_var):
                return True
    except Exception:
        # Fallback to standard core keys
        if (
            os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("HEX_ANTHROPIC_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("HEX_OPENAI_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("HEX_GEMINI_API_KEY")
            or os.environ.get("OPENROUTER_API_KEY")
            or os.environ.get("GROQ_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
        ):
            return True

    # 2. Check Antigravity OAuth tokens
    if os.environ.get("HEX_ANTIGRAVITY_TOKEN") or os.environ.get("ANTIGRAVITY_OAUTH_TOKEN"):
        return True

    # 3. Check Antigravity OAuth cached file
    cfg_dir = config_dir or (Path.home() / ".hex")
    auth_file = cfg_dir / "antigravity_auth.json"
    if auth_file.is_file():
        try:
            import json

            data = json.loads(auth_file.read_text(encoding="utf-8"))
            if data.get("access_token") or data.get("refresh_token"):
                return True
        except Exception:
            pass

    # 4. Check if explicitly set to local/offline mode
    cloud_prov = (os.environ.get("HEX_CLOUD_PROVIDER") or "").strip().lower()
    if cloud_prov in ("local", "offline", "ollama", "lmstudio"):
        return True

    return False


def get_auto_reflect_policy(workspace_root: Path | str | None = None) -> str:
    """Get the active auto-reflection policy ('cloud_only' | 'idle' | 'off').

    Priority:
    1. Explicit environment variable HEX_AUTO_REFLECT (not merely hydrated from another workspace)
    2. Local workspace .hex/config.yaml under learning.auto_reflect
    3. Global ~/.hex/config.yaml under learning.auto_reflect
    4. Managed environment fallback
    5. Default: 'cloud_only'
    """
    def _normalize_policy(raw_val: Any) -> str:
        if raw_val is False or str(raw_val).strip().lower() in ("off", "false", "no", "disabled", "0"):
            return "off"
        val = str(raw_val).strip().lower()
        if val in ("cloud_only", "cloud-only", "cloud"):
            return "cloud_only"
        if val in ("idle", "on_idle"):
            return "idle"
        return val

    env_val = (os.environ.get("HEX_AUTO_REFLECT") or "").strip()
    is_explicit_env = bool(env_val) and (
        "HEX_AUTO_REFLECT" not in _managed_environment
        or env_val != _managed_environment.get("HEX_AUTO_REFLECT")
    )
    if is_explicit_env:
        return _normalize_policy(env_val)

    # Candidate config files
    ws = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
    candidates = [
        ws / ".hex" / "config.yaml",
        Path.home() / ".hex" / "config.yaml",
    ]
    for cfg_path in candidates:
        if cfg_path.is_file():
            try:
                data = parse_config_yaml(cfg_path)
            except ConfigParseError:
                continue
            learning = data.get("learning", {})
            if isinstance(learning, dict) and "auto_reflect" in learning:
                return _normalize_policy(learning["auto_reflect"])

    if env_val:
        return _normalize_policy(env_val)

    return "cloud_only"


def should_execute_background_reflection(
    policy: str,
    router: Any | None = None,
    is_idle: bool = False,
) -> tuple[bool, str]:
    """Determine whether autonomous background reflection may proceed.

    Gated by hardware profiling and policy to protect unified memory on local
    Apple Silicon (M4/M-series) or local inference backends (Ollama, local vLLM).
    """
    norm_policy = (policy or "cloud_only").strip().lower()
    if norm_policy in ("off", "false", "no", "disabled", "0"):
        return False, "Autonomous reflection disabled (policy=off)"

    if norm_policy == "idle":
        if is_idle:
            return True, "Executing during idle"
        return False, "Deferred until idle"

    # Policy is "cloud_only" (or default fallback)
    if router is not None:
        # Check active provider name/type
        provider_name = (
            getattr(router, "active_provider", None)
            or getattr(router, "provider", None)
            or getattr(router, "provider_name", None)
            or getattr(router, "cloud_provider_type", None)
        )
        if provider_name and isinstance(provider_name, str):
            p_clean = provider_name.strip().lower()
            if p_clean in ("mlx", "ollama", "local", "vllm", "cpu", "metal", "lmstudio", "offline"):
                return False, "Suppressed background reflection on local hardware to prevent memory starvation"
            if p_clean in ("cloud", "anthropic", "openai", "gemini", "antigravity", "openrouter", "groq", "deepseek"):
                return True, "Cloud-routed reasoner active"

        # Check explicit is_cloud boolean
        is_cloud_val = getattr(router, "is_cloud", None)
        if isinstance(is_cloud_val, bool):
            if is_cloud_val:
                return True, "Cloud-routed reasoner active"
            return False, "Suppressed background reflection on local hardware to prevent memory starvation"

        # Check cloud_provider attribute on TwoTierModelRouter
        cp = getattr(router, "cloud_provider", None)
        if cp is None:
            return False, "Suppressed background reflection on local hardware to prevent memory starvation"

        # Check availability
        if hasattr(cp, "is_available") and callable(cp.is_available):
            try:
                if not cp.is_available():
                    return False, "Suppressed background reflection on local hardware to prevent memory starvation"
            except Exception:
                return False, "Suppressed background reflection on local hardware to prevent memory starvation"

        cp_type = (
            getattr(cp, "provider_type", None)
            or getattr(cp, "provider_name", None)
            or ""
        )
        if cp_type and isinstance(cp_type, str) and cp_type.strip().lower() in ("mlx", "ollama", "local", "vllm", "offline"):
            return False, "Suppressed background reflection on local hardware to prevent memory starvation"

        return True, "Cloud-routed reasoner active"

    # Fallback when router is None or didn't supply provider
    import platform

    cloud_prov = (os.environ.get("HEX_CLOUD_PROVIDER") or "").strip().lower()
    if cloud_prov in ("local", "offline", "ollama", "lmstudio", "mlx"):
        return False, "Suppressed background reflection on local hardware to prevent memory starvation"

    if cloud_prov in ("anthropic", "openai", "gemini", "antigravity", "openrouter", "groq", "deepseek"):
        return True, "Cloud-routed reasoner active"

    # Check if active credentials exist
    try:
        if has_active_credentials():
            return True, "Cloud-routed reasoner active"
    except Exception:
        pass

    # Local machine detection: Darwin ARM64 (Apple Silicon) or offline
    is_darwin_arm64 = platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64")
    if is_darwin_arm64:
        return False, "Suppressed background reflection on local hardware to prevent memory starvation"

    return False, "Suppressed background reflection on local hardware to prevent memory starvation"


def _normalize_retention(cfg: dict[str, Any]) -> dict[str, Any]:
    # Hand-edited config files may quote booleans; a truthy string like
    # "false" would silently re-enable auto vacuum downstream.
    value = cfg.get("auto_vacuum", True)
    if isinstance(value, str):
        cfg["auto_vacuum"] = value.strip().lower() not in ("false", "no", "off", "0")
    return cfg


def load_retention_config(workspace_root: Path | str | None = None) -> dict[str, Any]:
    """Load storage retention and garbage collection settings.

    Priority:
    1. Local workspace .hex/config.toml or .hex/config.yaml under [retention]
    2. Global ~/.hex/config.toml or ~/.hex/config.yaml under [retention]
    3. Defaults: workspace_ttl='24h', cas_ttl='7d', auto_vacuum=True
    """
    defaults = {
        "workspace_ttl": "24h",
        "cas_ttl": "7d",
        "auto_vacuum": True,
    }

    ws = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()
    candidates = [
        ws / ".hex" / "config.toml",
        ws / ".hex" / "config.yaml",
        Path.home() / ".hex" / "config.toml",
        Path.home() / ".hex" / "config.yaml",
    ]

    for p in candidates:
        if not p.is_file():
            continue
        try:
            if p.suffix == ".toml":
                try:
                    try:
                        import tomllib
                    except ModuleNotFoundError:
                        import tomli as tomllib
                    content = p.read_bytes()
                    data = tomllib.loads(content.decode("utf-8"))
                    ret = data.get("retention")
                    if isinstance(ret, dict):
                        return _normalize_retention({**defaults, **ret})
                except Exception:
                    pass
            elif p.suffix in (".yaml", ".yml"):
                data = parse_config_yaml(p)
                ret = data.get("retention")
                if isinstance(ret, dict):
                    return _normalize_retention({**defaults, **ret})
        except Exception:
            continue

    return defaults


def load_reasoning_effort(
    workspace_root: Path | str | None = None,
    config_dir: Path | str | None = None,
) -> str:
    """Load configured reasoning effort from environment or config.yaml.

    Defaults to 'medium' for reasoning models and 'none' for non-reasoning models.
    """
    env_effort = os.getenv("HEX_REASONING_EFFORT")
    if env_effort:
        return env_effort.strip().lower()

    candidates: list[Path] = []
    if config_dir:
        cd = Path(config_dir)
        candidates.append(cd if cd.name == "config.yaml" else cd / "config.yaml")
    if workspace_root:
        ws = Path(workspace_root)
        candidates.append(ws / ".hex" / "config.yaml")
    if not config_dir and not workspace_root:
        candidates.extend([
            Path.cwd() / ".hex" / "config.yaml",
            Path.home() / ".hex" / "config.yaml",
        ])

    for cfg_file in candidates:
        if cfg_file.is_file():
            try:
                data = parse_config_yaml(cfg_file)
            except ConfigParseError:
                continue
            m_sec = data.get("model") or data.get("models") or {}
            if isinstance(m_sec, dict):
                if m_sec.get("reasoning_effort"):
                    return str(m_sec["reasoning_effort"]).strip().lower()
                prov = str(m_sec.get("cloud_provider") or "")
                mid = str(m_sec.get("cloud_model_id") or "")
                if prov or mid:
                    try:
                        from harness_core.core.reasoning_effort import resolve_reasoning_effort
                        return resolve_reasoning_effort(prov, mid)
                    except Exception:
                        pass

    return "medium" if os.getenv("HEX_CLOUD_MODEL_ID") else "none"


