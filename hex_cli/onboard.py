"""HEX Onboarding Wizard (`hex onboard`).

Guides the operator through hardware discovery, snapshot & sandbox configuration,
Google Antigravity OAuth quota detection, model provider selection, web search engine,
remote messaging gateways (Telegram & Discord), credential storage, and ledger initialization.
"""

from __future__ import annotations

import os
# Keep shared stdlib bindings available to callers patching onboard helpers.
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from harness_core.config_loader import (
    ConfigParseError,
    load_hex_environment,
    parse_config_yaml,
    parse_env_file,
    update_config_yaml,
    update_config_yaml_model,
)
from harness_core.client.onboarding.verification import run_first_task_verification
from harness_core.platform.hardware import HardwareProfile
from harness_core.resources import bundled_skills_dir
from harness_core.storage.project_init import detect_project_stack, init_project
from harness_core.core.orchestrator import HarnessOrchestrator
from harness_core.providers.antigravity_provider import AntigravityOAuthManager
from harness_core.providers.cloud_provider import fetch_available_models
from harness_core.providers.registry import (
    CATEGORY_LABELS,
    PROVIDER_REGISTRY,
    ProviderSpec,
    get_all_provider_env_vars,
    get_provider_spec,
    list_providers,
)
from harness_core.client.ui_selector import prompt_secret, sanitize_pasted_input, select_option


HEX_BANNER = r"""
  ██╗  ██╗███████╗██╗  ██╗
  ██║  ██║██╔════╝╚██╗██╔╝
  ███████║█████╗   ╚███╔╝ 
  ██╔══██║██╔══╝   ██╔██╗ 
  ██║  ██║███████╗██╔╝ ██╗
  ╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝
  HEX Agent
"""


def _prompt_custom_base_url(default_url: str, display_name: str) -> str:
    """Prompt for a custom OpenAI-compatible base URL with scheme and /v1 checks."""
    fallback = default_url or "http://localhost:8000/v1"
    while True:
        entered = sanitize_pasted_input(
            input(f"  Enter {display_name} Base URL (default: {fallback}): ")
        ).strip()
        candidate = (entered or fallback).rstrip("/")
        if candidate.startswith(("http://", "https://")):
            url_lower = candidate.lower()
            looks_local = any(
                h in url_lower for h in ("localhost", "127.0.0.1", "0.0.0.0", ":11434", ":1234", ":8000", ":8080", ":5000")
            )
            if looks_local and not url_lower.endswith("/v1"):
                ans = sanitize_pasted_input(
                    input(f"  Local server URL '{candidate}' doesn't end with /v1. Add /v1? [Y/n]: ")
                ).strip().lower()
                if ans in ("", "y", "yes"):
                    candidate = f"{candidate}/v1"
            return candidate
        print(f"  ✖ Invalid URL '{candidate}' — must start with http:// or https://.")


def _probe_antigravity_token(token: str) -> bool:
    """Test whether an Antigravity OAuth access token is live and authenticated."""
    if not token or not token.strip():
        return False
    import urllib.request
    url = "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Content-Type": "application/json",
        "User-Agent": "HEX/0.1.0",
    }
    body = b'{"metadata":{"ideType":"ANTIGRAVITY","platform":"PLATFORM_UNSPECIFIED","pluginType":"GEMINI"}}'
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status in (200, 201)
    except Exception:
        return False


def run_onboard_wizard(
    *,
    config_dir: Path | None = None,
    non_interactive: bool = False,
    defaults_only: bool = False,
    target_stage: str | None = None,
    target_provider: str | None = None,
    target_model: str | None = None,
    auto_mode: bool = False,
    quick: bool = False,
    blank_slate: bool = False,
    reset: bool = False,
    target_reasoning_effort: str | None = None,
    first_task_beat: bool = True,
) -> dict[str, Any]:
    """Execute the interactive or automated onboarding sequence for HEX."""
    cfg_dir = config_dir or (Path.home() / ".hex")
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        test_file = cfg_dir / ".write_test"
        test_file.touch()
        test_file.unlink()
    except (PermissionError, OSError):
        cfg_dir = Path(".hex").resolve()
        cfg_dir.mkdir(parents=True, exist_ok=True)
    credentials_file = cfg_dir / "credentials.env"
    config_file = cfg_dir / "config.yaml"

    if reset:
        if config_file.is_file():
            try:
                config_file.unlink()
            except Exception:
                pass
        if credentials_file.is_file():
            try:
                credentials_file.unlink()
            except Exception:
                pass
        print("\n  ✓ Existing configuration reset to factory defaults.\n")

    profile = HardwareProfile.detect()

    if auto_mode:
        from harness_core.client.auto_setup import execute_auto_setup
        res = execute_auto_setup(config_dir=cfg_dir)
        m_cfg = res["synthesized"]["model"]
        s_cfg = res["synthesized"]["web_search"]
        msg_cfg = res["synthesized"]["messaging"]
        print(HEX_BANNER)
        print("Welcome to HEX Agent (Autonomous Setup Mode).")
        print("=" * 64)
        print(f"  OS / Architecture:  {profile.os_name} ({profile.arch})")
        print(f"  Hardware Model:     {profile.machine_model}")
        print(f"  System Memory:      {profile.ram_gb} GB RAM")
        print(f"  Active Model:       {m_cfg['cloud_provider']} ({m_cfg['cloud_model_id']})")
        print(f"  Reasoning Effort:   {m_cfg['reasoning_effort']}")
        print(f"  Context Compressor: {m_cfg['compressor_mode']}")
        print(f"  Web Search:         {s_cfg['provider']}")
        print(f"  Telegram Bot:       {'Enabled' if msg_cfg['telegram']['enabled'] else 'Disabled'}")
        print(f"  Discord Bot:        {'Enabled' if msg_cfg['discord']['enabled'] else 'Disabled'}")
        print("=" * 64)
        print(f"\n✓ Autonomous setup complete! Configured in {res['config_file']}\n")
        return res

    ag_mgr = AntigravityOAuthManager(auth_file=cfg_dir / "antigravity_auth.json")
    ag_cred = ag_mgr.resolve_credential(auto_refresh=True)

    print(HEX_BANNER)
    print("Welcome to HEX Agent.")
    print("=" * 64)
    print(f"  OS / Architecture:  {profile.os_name} ({profile.arch})")
    print(f"  Hardware Model:     {profile.machine_model}")
    print(f"  System Memory:      {profile.ram_gb} GB RAM")
    print(f"  CoW Snapshot Mode:  {profile.cow_backend}")
    sandbox_mode = (
        "trusted local execution — no filesystem confinement"
        if profile.sandbox_backend == "restricted_subprocess"
        else "confined"
    )
    print(f"  Execution Sandbox:  {profile.sandbox_backend} ({sandbox_mode})")
    if profile.is_apple_silicon:
        print("  Local Acceleration: Metal (Apple Silicon)")
    elif profile.has_cuda:
        print("  Local Acceleration: NVIDIA CUDA (GPU compute)")
    else:
        print("  Local Acceleration: Host CPU (Cross-platform standard)")
    if ag_cred and (ag_cred.access_token or ag_cred.refresh_token):
        if ag_cred.is_expired():
            print(f"  Antigravity Quota:  Expired ({ag_cred.source}) — Re-authentication required")
        else:
            print(f"  Antigravity Quota:  Detected ({ag_cred.source}) — Ready for subscription quota routing")
    else:
        print("  Antigravity Quota:  Ready to link via `hex auth antigravity`")
    print("=" * 64)
    print()

    # Discover existing configuration and credentials if already configured
    existing_config: dict[str, Any] = {}
    if config_file.is_file():
        existing_config = parse_config_yaml(config_file)

    # Also inspect local project .hex/config.yaml if running in a project workspace without custom config_dir
    if config_dir is None:
        local_proj_cfg = Path.cwd() / ".hex" / "config.yaml"
        if local_proj_cfg.is_file() and local_proj_cfg.resolve() != config_file.resolve():
            loaded_p = parse_config_yaml(local_proj_cfg)
            if isinstance(loaded_p, dict) and "model" in loaded_p:
                existing_config.setdefault("model", {}).update(loaded_p["model"])

    creds_files = [credentials_file]
    if config_dir is None:
        p_cred = Path.cwd() / ".hex" / "credentials.env"
        if p_cred.is_file() and p_cred.resolve() != credentials_file.resolve():
            creds_files.append(p_cred)

    existing_creds: dict[str, str] = {}
    for cf in creds_files:
        if cf.is_file():
            try:
                for k, v in parse_env_file(cf).items():
                    if v.strip() or k not in existing_creds:
                        existing_creds[k] = v
            except Exception:
                pass

    is_already_configured = bool(existing_creds or existing_config)

    existing_provider = (
        existing_creds.get("HEX_CLOUD_PROVIDER")
        or (existing_config.get("model") or {}).get("cloud_provider")
    )
    existing_model_id = (
        existing_creds.get("HEX_CLOUD_MODEL_ID")
        or (existing_config.get("model") or {}).get("cloud_model_id")
    )
    existing_base_url = (
        existing_creds.get("HEX_CLOUD_BASE_URL")
        or (existing_config.get("model") or {}).get("cloud_base_url")
        or ""
    )
    existing_profile = (
        (existing_config.get("model") or {}).get("profile")
    )
    existing_search = (
        existing_creds.get("HEX_WEB_SEARCH_PROVIDER")
        or (existing_config.get("web_search") or {}).get("provider")
    )
    existing_telegram = existing_creds.get("HEX_TELEGRAM_BOT_TOKEN")
    existing_telegram_users = existing_creds.get("HEX_TELEGRAM_ALLOWED_USERS")
    existing_discord = existing_creds.get("HEX_DISCORD_BOT_TOKEN")
    existing_discord_hook = existing_creds.get("HEX_DISCORD_WEBHOOK_URL")
    existing_antigravity_token = (
        (ag_cred.access_token if ag_cred and ag_cred.access_token else "")
        or existing_creds.get("HEX_ANTIGRAVITY_TOKEN", "")
    )
    existing_anthropic_key = existing_creds.get("ANTHROPIC_API_KEY", "")
    existing_openai_key = existing_creds.get("OPENAI_API_KEY", "")
    existing_gemini_key = existing_creds.get("GEMINI_API_KEY", "")
    existing_tavily_key = existing_creds.get("TAVILY_API_KEY", "")
    existing_brave_key = existing_creds.get("BRAVE_API_KEY", "")

    norm_stage = (target_stage or "").lower().strip()
    is_model_stage = norm_stage in ("model", "models", "provider", "brain")
    is_search_stage = norm_stage in ("search", "web_search", "web")
    is_messaging_stage = norm_stage in ("messaging", "msg", "telegram", "discord", "gateway", "gateways")

    if norm_stage and not (is_model_stage or is_search_stage or is_messaging_stage or norm_stage == "all"):
        print(f"\n✖ Unrecognized setup target: '{target_stage}'")
        print("  Available targets:")
        print("    • hex setup model      (Configure model provider, brain & active model)")
        print("    • hex setup search     (Configure autonomous web search engine)")
        print("    • hex setup messaging  (Configure remote Telegram & Discord bot gateways)")
        print("    • hex setup            (Run complete end-to-end setup wizard)\n")
        return {"status": "error", "error": f"Unrecognized setup target: {target_stage}"}

    should_run_model = not (is_search_stage or is_messaging_stage)
    should_run_search = not (is_model_stage or is_messaging_stage)
    should_run_messaging = not (is_model_stage or is_search_stage)

    if target_reasoning_effort:
        from harness_core.core.reasoning_effort import canonical_effort
        existing_reasoning_effort_override = canonical_effort(target_reasoning_effort)
    else:
        existing_reasoning_effort_override = None

    if blank_slate:
        compressor_mode = "deterministic"
        web_search_provider = "none"
        should_run_search = False
        should_run_messaging = False
        telegram_token = ""
        discord_token = ""
        if not target_provider and not existing_provider:
            if ag_cred and not ag_cred.is_expired() and (ag_cred.access_token or ag_cred.refresh_token):
                cloud_provider = "antigravity"
                cloud_model_id = "gemini-2.5-pro"
                model_profile = "antigravity_hybrid" if profile.is_apple_silicon else "antigravity"
            else:
                cloud_provider = "local"
                cloud_model_id = "llama3.2:latest"
                model_profile = "local"
            should_run_model = False

    if quick and is_already_configured:
        if existing_provider:
            should_run_model = False
            cloud_provider = existing_provider
            cloud_model_id = existing_model_id
        if existing_search:
            should_run_search = False
            web_search_provider = existing_search
        if existing_telegram or existing_discord or existing_config.get("messaging"):
            should_run_messaging = False

        if not should_run_model and not should_run_search and not should_run_messaging:
            print("\n  ✓ Quick check: all core components already configured! Nothing to update.")
            print("    Use 'hex setup' without --quick to reconfigure or 'hex setup --reset' to start fresh.\n")
            return {
                "status": "ready",
                "mode": "quick",
                "config_file": str(config_file),
                "credentials_file": str(credentials_file),
                "cloud_provider": existing_provider or "antigravity",
                "cloud_model_id": existing_model_id or "",
                "reasoning_effort": existing_reasoning_effort_override or (existing_config.get("model") or {}).get("reasoning_effort") or "medium",
            }

    if target_provider:
        existing_provider = target_provider.strip().lower()
        should_run_model = True
    if target_model:
        existing_model_id = target_model.strip()

    # Initial state resolving existing settings first
    cloud_provider = existing_provider or "antigravity"
    cloud_model_id = existing_model_id or ("claude-opus-4-6-thinking" if cloud_provider == "antigravity" else "")
    cloud_base_url = existing_base_url
    active_provider_key = ""
    active_provider_key_var = ""
    model_profile = existing_profile or (
        "antigravity_hybrid" if profile.is_apple_silicon and cloud_provider == "antigravity" else ("hybrid" if profile.is_apple_silicon else "cloud")
    )
    compressor_mode = (
        existing_creds.get("HEX_COMPRESSOR_MODE")
        or (existing_config.get("model") or {}).get("compressor_mode")
        or ("deterministic" if blank_slate else "deterministic")
    )
    existing_reasoning_effort = (
        existing_reasoning_effort_override
        or existing_creds.get("HEX_REASONING_EFFORT")
        or (existing_config.get("model") or {}).get("reasoning_effort")
        or ""
    )
    reasoning_effort = existing_reasoning_effort or "medium"

    anthropic_key = existing_anthropic_key
    openai_key = existing_openai_key
    gemini_key = existing_gemini_key
    antigravity_token = existing_antigravity_token

    web_search_provider = "none" if blank_slate else (existing_search or "duckduckgo")
    tavily_key = existing_tavily_key
    brave_key = existing_brave_key

    telegram_token = "" if blank_slate else (existing_telegram or "")
    telegram_allowed = existing_telegram_users or ""
    discord_token = "" if blank_slate else (existing_discord or "")
    discord_webhook = existing_discord_hook or ""

    provider_name_map = {
        "antigravity": "Google Antigravity",
        "anthropic": "Anthropic",
        "openai": "OpenAI",
        "gemini": "Google Gemini",
        "local": "Local Offline Model",
    }

    if not non_interactive and not defaults_only:
        # Step 1: Model Provider Selection
        if should_run_model:
            def _prov_label(pkey: str, label: str) -> str:
                if existing_provider == pkey:
                    return f"{label} [Currently Configured]"
                return label

            provider_options: list[tuple[str, str]] = [
                ("antigravity", _prov_label("antigravity", "Google Antigravity OAuth (Included Quota / Auto-detect IDE session)")),
                ("anthropic", _prov_label("anthropic", "Anthropic API Key (Claude 3.7 / 3.5 Sonnet / Opus)")),
                ("openai", _prov_label("openai", "OpenAI API Key (GPT-4o / o1 / o3-mini)")),
                ("gemini", _prov_label("gemini", "Google Gemini API Key (Gemini 2.5 Pro / Flash)")),
                ("openrouter", _prov_label("openrouter", "OpenRouter (Unified Gateway • 300+ frontier & open-weight models)")),
                ("deepseek", _prov_label("deepseek", "DeepSeek API Key (DeepSeek-V3 / R1)")),
                ("groq", _prov_label("groq", "Groq Cloud API Key (Ultra-fast LPU inference • Llama 3.3)")),
                ("xai", _prov_label("xai", "xAI API Key (Grok 2 / Grok 3)")),
                ("cerebras", _prov_label("cerebras", "Cerebras API Key (Ultra-fast inference • 1800+ tok/s)")),
                ("together", _prov_label("together", "Together AI API Key (Open-source model cloud)")),
                ("mistral", _prov_label("mistral", "Mistral AI API Key (Mistral Large / Pixtral / Codestral)")),
                ("fireworks", _prov_label("fireworks", "Fireworks AI API Key (Production open-weight inference)")),
                ("nvidia", _prov_label("nvidia", "NVIDIA NIM API Key (Enterprise accelerated models)")),
                ("alibaba", _prov_label("alibaba", "Alibaba Cloud / Qwen API Key (Qwen 2.5 series / DashScope)")),
                ("minimax", _prov_label("minimax", "MiniMax API Key (MiniMax-01 series)")),
                ("kimi", _prov_label("kimi", "Kimi / Moonshot API Key (Moonshot AI long-context)")),
                ("zai", _prov_label("zai", "Z.AI / GLM API Key (GLM-4 frontier models)")),
                ("ai-gateway", _prov_label("ai-gateway", "Vercel AI Gateway (Unified edge AI gateway)")),
                ("huggingface", _prov_label("huggingface", "Hugging Face Serverless API Key (Open-access models)")),
                ("azure", _prov_label("azure", "Azure OpenAI / Foundry (Enterprise cloud deployment)")),
                ("bedrock", _prov_label("bedrock", "AWS Bedrock (Enterprise foundation models)")),
                ("vertex", _prov_label("vertex", "Google Cloud Vertex AI (Enterprise Gemini on GCP)")),
                ("ollama", _prov_label("ollama", "Ollama Local API (http://localhost:11434)")),
                ("lmstudio", _prov_label("lmstudio", "LM Studio Local API (http://localhost:1234/v1)")),
                ("local", _prov_label("local", "Local AI / Offline Models (Ollama / Local LLM / MLX — Zero egress)")),
                ("custom", _prov_label("custom", "Custom OpenAI-Compatible Endpoint (vLLM / SGLang / LiteLLM / Proxy)")),
            ]

            provider_keys = [k for k, _ in provider_options]
            default_prov_idx = 0
            if existing_provider in provider_keys:
                default_prov_idx = provider_keys.index(existing_provider)
            elif existing_provider and get_provider_spec(existing_provider):
                spec = get_provider_spec(existing_provider)
                assert spec is not None
                provider_options.insert(0, (spec.id, f"{spec.display_name} [Currently Configured]"))
                default_prov_idx = 0

            if target_provider:
                selected_provider_key = target_provider.strip().lower()
            else:
                tier_options: list[tuple[str, str]] = []
                if existing_provider:
                    tier_options.append(("keep_current", f"Keep Currently Configured: {existing_provider} ({existing_model_id or 'default'})"))
                tier_options.extend([
                    ("recommended", "★ Recommended & Included (Antigravity Included Quota, Claude 3.7, GPT-4o, Gemini 2.5)"),
                    ("gateways", "Unified Gateways (OpenRouter, Vercel AI Gateway — 300+ models)"),
                    ("local", "Local Offline & Zero-Egress (Ollama, LM Studio, Local LLM / MLX)"),
                    ("enterprise", "Enterprise Cloud & High-Speed (DeepSeek, Groq, Cerebras, Bedrock, Vertex, Azure)"),
                    ("all", "Browse All 26 Providers (Flat Alphabetical List)"),
                ])

                tier_idx = select_option(
                    "Select Model Provider Category:",
                    tier_options,
                    default_index=0,
                )
                chosen_tier = tier_options[tier_idx][0]

                if chosen_tier == "keep_current":
                    selected_provider_key = "keep_current"
                elif chosen_tier == "recommended":
                    sub_opts = [
                        ("antigravity", _prov_label("antigravity", "Google Antigravity OAuth (Included Quota / Auto-detect IDE session)")),
                        ("anthropic", _prov_label("anthropic", "Anthropic API Key (Claude 3.7 / 3.5 Sonnet / Opus)")),
                        ("openai", _prov_label("openai", "OpenAI API Key (GPT-4o / o1 / o3-mini)")),
                        ("gemini", _prov_label("gemini", "Google Gemini API Key (Gemini 2.5 Pro / Flash)")),
                    ]
                    s_idx = select_option("Select Recommended Provider:", sub_opts, default_index=0)
                    selected_provider_key = sub_opts[s_idx][0]
                elif chosen_tier == "gateways":
                    sub_opts = [
                        ("openrouter", _prov_label("openrouter", "OpenRouter (Unified Gateway • 300+ frontier & open-weight models)")),
                        ("ai-gateway", _prov_label("ai-gateway", "Vercel AI Gateway (Unified edge AI gateway)")),
                    ]
                    s_idx = select_option("Select Gateway Provider:", sub_opts, default_index=0)
                    selected_provider_key = sub_opts[s_idx][0]
                elif chosen_tier == "local":
                    sub_opts = [
                        ("ollama", _prov_label("ollama", "Ollama Local API (http://localhost:11434)")),
                        ("lmstudio", _prov_label("lmstudio", "LM Studio Local API (http://localhost:1234/v1)")),
                        ("local", _prov_label("local", "Local AI / Offline Models (Ollama / Local LLM / MLX — Zero egress)")),
                        ("custom", _prov_label("custom", "Custom OpenAI-Compatible Endpoint (vLLM / SGLang / LiteLLM / Proxy)")),
                    ]
                    s_idx = select_option("Select Local / Offline Provider:", sub_opts, default_index=0)
                    selected_provider_key = sub_opts[s_idx][0]
                elif chosen_tier == "enterprise":
                    sub_opts = [
                        ("deepseek", _prov_label("deepseek", "DeepSeek API Key (DeepSeek-V3 / R1)")),
                        ("groq", _prov_label("groq", "Groq Cloud API Key (Ultra-fast LPU inference • Llama 3.3)")),
                        ("cerebras", _prov_label("cerebras", "Cerebras API Key (Ultra-fast inference • 1800+ tok/s)")),
                        ("xai", _prov_label("xai", "xAI API Key (Grok 2 / Grok 3)")),
                        ("together", _prov_label("together", "Together AI API Key (Open-source model cloud)")),
                        ("mistral", _prov_label("mistral", "Mistral AI API Key (Mistral Large / Pixtral / Codestral)")),
                        ("fireworks", _prov_label("fireworks", "Fireworks AI API Key (Production open-weight inference)")),
                        ("nvidia", _prov_label("nvidia", "NVIDIA NIM API Key (Enterprise accelerated models)")),
                        ("alibaba", _prov_label("alibaba", "Alibaba Cloud / Qwen API Key (Qwen 2.5 series / DashScope)")),
                        ("minimax", _prov_label("minimax", "MiniMax API Key (MiniMax-01 series)")),
                        ("kimi", _prov_label("kimi", "Kimi / Moonshot API Key (Moonshot AI long-context)")),
                        ("zai", _prov_label("zai", "Z.AI / GLM API Key (GLM-4 frontier models)")),
                        ("azure", _prov_label("azure", "Azure OpenAI / Foundry (Enterprise cloud deployment)")),
                        ("bedrock", _prov_label("bedrock", "AWS Bedrock (Enterprise foundation models)")),
                        ("vertex", _prov_label("vertex", "Google Cloud Vertex AI (Enterprise Gemini on GCP)")),
                        ("huggingface", _prov_label("huggingface", "Hugging Face Serverless API Key (Open-access models)")),
                    ]
                    s_idx = select_option("Select Enterprise Cloud Provider:", sub_opts, default_index=0)
                    selected_provider_key = sub_opts[s_idx][0]
                else:
                    p_idx = select_option(
                        "Select Primary Model Provider & Brain:",
                        provider_options,
                        default_index=default_prov_idx,
                    )
                    selected_provider_key = provider_options[p_idx][0]

            if selected_provider_key == "keep_current":
                cloud_provider = existing_provider or "antigravity"
                cloud_model_id = existing_model_id or ("gemini-2.5-pro" if cloud_provider == "antigravity" else "")
                cloud_base_url = existing_base_url
                model_profile = existing_profile or ("antigravity_hybrid" if profile.is_apple_silicon and cloud_provider == "antigravity" else ("hybrid" if profile.is_apple_silicon else "cloud"))
                provider_title = existing_provider or "Currently Configured"
                print(f"  ✓ Retaining currently configured provider: {cloud_provider} ({cloud_model_id})\n")
            elif selected_provider_key == "antigravity":
                cloud_provider = "antigravity"
                cloud_base_url = ""
                model_profile = "antigravity_hybrid" if profile.is_apple_silicon else "antigravity"
                provider_title = "Google Antigravity"

                if antigravity_token:
                    if ag_cred and ag_cred.access_token:
                        antigravity_token = ag_cred.access_token
                    ag_is_expired = bool(ag_cred and ag_cred.is_expired())
                    tok_preview = antigravity_token[:12] if len(antigravity_token) > 12 else antigravity_token
                    keep_label = (
                        f"Use stored Antigravity session ({tok_preview}... — EXPIRED, re-auth needed)"
                        if ag_is_expired
                        else f"Use currently configured Antigravity session ({tok_preview}...)"
                    )
                    auth_options: list[tuple[str, str]] = [
                        ("keep", keep_label),
                        ("browser", "Sign in with Google in browser (Browser PKCE OAuth 2.0)"),
                        ("manual", "Enter OAuth token manually (ya29... / 1//...)"),
                    ]
                    a_idx = select_option(
                        "Google Antigravity Authentication:",
                        auth_options,
                        default_index=1 if ag_is_expired else 0,
                    )
                    chosen_auth = auth_options[a_idx][0]

                    if chosen_auth == "keep":
                        if ag_mgr:
                            try:
                                refreshed = ag_mgr.resolve_credential(auto_refresh=True)
                                if refreshed and refreshed.access_token:
                                    antigravity_token = refreshed.access_token
                                    ag_cred = refreshed
                                    ag_is_expired = refreshed.is_expired()
                            except Exception:
                                pass
                        if ag_is_expired:
                            err_hint = getattr(ag_mgr, "last_refresh_error", None)
                            if err_hint:
                                print(f"  ⚠ Stored session is expired and could not auto-refresh: {err_hint}")
                            else:
                                print("  ⚠ Keeping expired Antigravity session; live API calls may return 401.\n")
                        else:
                            print("  ✓ Keeping currently configured Antigravity session.\n")
                    elif chosen_auth == "browser":
                        ag_client_id = (
                            os.getenv("HEX_ANTIGRAVITY_CLIENT_ID")
                            or os.getenv("ANTIGRAVITY_CLIENT_ID")
                            or ""
                        ).strip()
                        if not ag_client_id:
                            print("\n  ⚠ Google Antigravity Browser OAuth requires an OAuth Client ID.")
                            ag_client_id = input("  Enter Google OAuth Client ID (or press Enter for manual token entry): ").strip()
                        if ag_client_id:
                            pkce = ag_mgr.generate_pkce_pair()
                            auth_url = ag_mgr.build_authorization_url(pkce["challenge"], client_id=ag_client_id)
                            print("\n  1. Opening Google Antigravity Sign-In in your browser...")
                            print(f"     URL: {auth_url}\n")
                            try:
                                import webbrowser

                                webbrowser.open(auth_url)
                            except Exception:
                                pass
                            print("  2. After signing in, copy the redirected URL from your browser address bar")
                            print("     (e.g., http://localhost:8420/?code=... or just the code parameter).")
                            code_in = input("  Paste redirected URL or authorization code: ").strip()
                            if code_in:
                                try:
                                    cred = ag_mgr.exchange_code_for_tokens(code_in, pkce["verifier"], client_id=ag_client_id)
                                    antigravity_token = cred.access_token
                                    ag_cred = cred
                                    print(f"\n  ✓ Successfully authenticated with Google Antigravity!\n")
                                except Exception as exc:
                                    print(f"\n  ✖ OAuth exchange error: {exc}\n")
                        else:
                            chosen_auth = "manual"
                    if chosen_auth == "manual":
                        k_ag = prompt_secret("  Enter Antigravity OAuth Token: ")
                        if k_ag:
                            antigravity_token = k_ag
                else:
                    auth_options = [
                        ("browser", "Sign in with Google in browser (Browser PKCE OAuth 2.0)"),
                        ("manual", "Enter OAuth token manually (ya29... / 1//...)"),
                        ("skip", "Skip for now (configure later)"),
                    ]
                    a_idx = select_option("Google Antigravity Authentication:", auth_options, default_index=0)
                    chosen_auth = auth_options[a_idx][0]
                    if chosen_auth == "browser":
                        ag_client_id = (
                            os.getenv("HEX_ANTIGRAVITY_CLIENT_ID")
                            or os.getenv("ANTIGRAVITY_CLIENT_ID")
                            or ""
                        ).strip()
                        if not ag_client_id:
                            print("\n  ⚠ Google Antigravity Browser OAuth requires an OAuth Client ID.")
                            ag_client_id = input("  Enter Google OAuth Client ID (or press Enter for manual token entry): ").strip()
                        if ag_client_id:
                            pkce = ag_mgr.generate_pkce_pair()
                            auth_url = ag_mgr.build_authorization_url(pkce["challenge"], client_id=ag_client_id)
                            print("\n  1. Opening Google Antigravity Sign-In in your browser...")
                            print(f"     URL: {auth_url}\n")
                            try:
                                import webbrowser

                                webbrowser.open(auth_url)
                            except Exception:
                                pass
                            print("  2. After signing in, copy the redirected URL from your browser address bar")
                            print("     (e.g., http://localhost:8420/?code=... or just the code parameter).")
                            code_in = input("  Paste redirected URL or authorization code: ").strip()
                            if code_in:
                                try:
                                    cred = ag_mgr.exchange_code_for_tokens(code_in, pkce["verifier"], client_id=ag_client_id)
                                    antigravity_token = cred.access_token
                                    ag_cred = cred
                                    print(f"\n  ✓ Successfully authenticated with Google Antigravity!\n")
                                except Exception as exc:
                                    print(f"\n  ✖ OAuth exchange error: {exc}\n")
                        else:
                            chosen_auth = "manual"
                    if chosen_auth == "manual":
                        k_ag = prompt_secret("  Enter Antigravity OAuth Token: ")
                        if k_ag:
                            antigravity_token = k_ag

                print("  ◈ Querying available models from Google Antigravity...")
                try:
                    discovered_models = fetch_available_models("antigravity", api_key=antigravity_token)
                except Exception as exc:
                    print(f"  ⚠ Live model query failed: {exc}")
                    discovered_models = []
                model_options: list[tuple[str, str]] = []
                if existing_model_id and existing_provider == "antigravity":
                    curr_label = existing_model_id
                    for mid, mlabel in (discovered_models or []):
                        if mid == existing_model_id:
                            curr_label = mlabel
                            break
                    model_options.append(("keep", f"Use currently configured ({curr_label})"))
                for mid, mlabel in (discovered_models or []):
                    if mid != existing_model_id:
                        model_options.append((mid, mlabel))

                if model_options:
                    m_idx = select_option(f"Select Primary {provider_title} Model:", model_options, default_index=0)
                    chosen_mid = model_options[m_idx][0]
                    cloud_model_id = existing_model_id if chosen_mid == "keep" else chosen_mid
                    print(f"  ✓ Active model selected: {cloud_model_id}\n")
                else:
                    print(f"  ℹ [Offline/Manual Entry] Live model discovery was unavailable for {provider_title}.")
                    same_ag_mid = existing_model_id if existing_provider == "antigravity" else ""
                    default_mid = same_ag_mid or "gemini-2.5-pro"
                    manual_mid = input(f"  Enter {provider_title} Model ID (default: {default_mid}): ").strip()
                    cloud_model_id = manual_mid or default_mid
                    print(f"  ✓ Active model configured (offline mode): {cloud_model_id}\n")

            elif selected_provider_key == "local":
                cloud_provider = "local"
                cloud_base_url = ""
                model_profile = "local"
                provider_title = "Local"

                print("  ◈ Checking local model runtimes...")
                try:
                    all_local = fetch_available_models("local")
                except Exception as exc:
                    print(f"  ⚠ Local discovery error: {exc}")
                    all_local = []

                model_options = []
                if existing_model_id and existing_provider == "local":
                    curr_label = existing_model_id
                    for mid, mlabel in all_local:
                        if mid == existing_model_id:
                            curr_label = mlabel
                            break
                    model_options.append(("keep", f"Use currently configured ({curr_label})"))
                for mid, mlabel in all_local:
                    if mid != existing_model_id:
                        model_options.append((mid, mlabel))

                if model_options:
                    m_idx = select_option(f"Select Primary {provider_title} Model:", model_options, default_index=0)
                    chosen_mid = model_options[m_idx][0]
                    cloud_model_id = existing_model_id if chosen_mid == "keep" else chosen_mid
                else:
                    print("  ℹ No local models discovered in Ollama or HuggingFace/LM-Studio cache.")
                    manual_model = input("  Enter Local Model Path or HuggingFace ID / Tag: ").strip()
                    cloud_model_id = manual_model if manual_model else (existing_model_id or "qwen2.5-coder:7b")
                print("  ✓ Local offline profile configured. Zero external network egress.\n")

            else:
                spec = get_provider_spec(selected_provider_key) or ProviderSpec(
                    id=selected_provider_key,
                    display_name=selected_provider_key.title(),
                    default_base_url="https://api.openai.com/v1",
                    default_model="gpt-4o",
                )
                provider_title = spec.display_name
                cloud_provider = spec.id
                model_profile = (
                    "local"
                    if spec.id == "local"
                    else ("hybrid" if profile.is_apple_silicon else "cloud")
                )

                # Resolve existing key
                current_key = spec.resolve_api_key()
                if not current_key:
                    for env_k in spec.env_vars:
                        if existing_creds.get(env_k):
                            current_key = existing_creds[env_k]
                            break

                # Handle API Key
                if spec.id == "custom":
                    env_name = spec.env_vars[0] if spec.env_vars else "HEX_CUSTOM_API_KEY"
                    if not current_key:
                        api_key = prompt_secret(
                            f"Enter {spec.display_name} API Key ({env_name}, or press Enter if none): "
                        )
                    else:
                        k_prev = f"...{current_key[-4:]}" if len(current_key) >= 4 else "configured"
                        new_key = prompt_secret(
                            f"Enter {spec.display_name} API Key (Press Enter to keep {k_prev}, or '-' to clear): "
                        )
                        if new_key.strip() == "-":
                            api_key = ""
                        else:
                            api_key = new_key.strip() if new_key.strip() else current_key
                elif spec.is_local:
                    api_key = current_key or ""
                else:
                    if spec.signup_url:
                        print(f"  ℹ Get an API key at: {spec.signup_url}")
                    if not current_key:
                        api_key = prompt_secret(f"Enter {spec.display_name} API Key ({spec.env_vars[0]}): ")
                    else:
                        k_prev = f"...{current_key[-4:]}" if len(current_key) >= 4 else "configured"
                        new_key = prompt_secret(
                            f"Enter {spec.display_name} API Key (Press Enter to keep currently configured {k_prev}): "
                        )
                        api_key = new_key.strip() if new_key.strip() else current_key

                active_provider_key = api_key
                active_provider_key_var = spec.env_vars[0] if spec.env_vars else f"{spec.id.upper().replace('-', '_')}_API_KEY"
                if spec.id == "anthropic":
                    anthropic_key = api_key
                elif spec.id == "openai":
                    openai_key = api_key
                elif spec.id == "gemini":
                    gemini_key = api_key

                # Handle Base URL
                same_provider_base_url = existing_base_url if existing_provider == spec.id else ""
                if spec.id in ("custom", "ollama", "lmstudio") or same_provider_base_url:
                    def_url = same_provider_base_url or spec.default_base_url or ""
                    if spec.id == "custom":
                        cloud_base_url = _prompt_custom_base_url(def_url, spec.display_name)
                    elif spec.is_local:
                        entered_url = sanitize_pasted_input(
                            input(f"  Enter {spec.display_name} Base URL (Press Enter for '{def_url}'): ")
                        ).strip()
                        cloud_base_url = entered_url or def_url
                    else:
                        cloud_base_url = def_url
                else:
                    cloud_base_url = spec.default_base_url or ""

                # Live / Curated Model Discovery
                print(f"  ◈ Querying available models from {spec.display_name}...")
                try:
                    if cloud_base_url and cloud_base_url != spec.default_base_url:
                        discovered_models = fetch_available_models(spec.id, api_key=api_key, base_url=cloud_base_url)
                    else:
                        discovered_models = fetch_available_models(spec.id, api_key=api_key)
                except Exception as exc:
                    print(f"  ⚠ Live model query failed: {exc}")
                    if spec.id == "custom":
                        discovered_models = []
                    else:
                        discovered_models = list(spec.curated_models) if spec and spec.curated_models else []

                model_options = []
                if existing_model_id and existing_provider == spec.id:
                    curr_label = existing_model_id
                    for mid, mlabel in (discovered_models or []):
                        if mid == existing_model_id:
                            curr_label = mlabel
                            break
                    model_options.append(("keep", f"Use currently configured ({curr_label})"))
                for mid, mlabel in (discovered_models or []):
                    if mid != existing_model_id:
                        model_options.append((mid, mlabel))
                if model_options and spec.id == "custom":
                    model_options.append(("__manual__", "Enter a model ID manually..."))

                same_provider_mid = existing_model_id if existing_provider == spec.id else ""
                if model_options:
                    m_idx = select_option(f"Select Primary {provider_title} Model:", model_options, default_index=0)
                    chosen_mid = model_options[m_idx][0]
                    if chosen_mid == "__manual__":
                        default_mid = same_provider_mid or spec.default_model
                        manual_mid = input(f"  Enter {provider_title} Model ID (default: {default_mid}): ").strip()
                        cloud_model_id = manual_mid or default_mid
                    else:
                        cloud_model_id = existing_model_id if chosen_mid == "keep" else chosen_mid
                    print(f"  ✓ Active model selected: {cloud_model_id}\n")
                else:
                    print(f"  ℹ [Offline/Manual Entry] Live model discovery was unavailable for {provider_title}.")
                    default_mid = same_provider_mid or spec.default_model
                    manual_mid = input(f"  Enter {provider_title} Model ID (default: {default_mid}): ").strip()
                    cloud_model_id = manual_mid or default_mid
                    print(f"  ✓ Active model configured (offline mode): {cloud_model_id}\n")

        # Step 1b: Extended Thinking / Reasoning Effort Selection
        from harness_core.core.reasoning_effort import model_supports_reasoning
        supports_reasoning = model_supports_reasoning(cloud_provider, cloud_model_id)
        if target_reasoning_effort:
            from harness_core.core.reasoning_effort import canonical_effort
            reasoning_effort = canonical_effort(target_reasoning_effort)
            print(f"  ✓ Reasoning effort configured (from flag): {reasoning_effort}\n")
        elif blank_slate:
            reasoning_effort = existing_reasoning_effort or "medium"
        elif supports_reasoning:
            if not non_interactive and not defaults_only and should_run_model:
                effort_options: list[tuple[str, str]] = []
                if is_already_configured and existing_reasoning_effort:
                    effort_options.append(("keep", f"Use currently configured ({existing_reasoning_effort})"))
                effort_options.extend([
                    ("low", "Low — Fast response with light reasoning budget"),
                    ("medium", "Medium — Balanced speed and analytical depth [Recommended]"),
                    ("high", "High — Deep analytical reasoning and extensive verification"),
                    ("max", "Max — Maximum reasoning token budget for complex logic"),
                    ("none", "None / Disabled — Disable extended thinking tokens"),
                ])
                def_idx = 0 if (is_already_configured and existing_reasoning_effort) else 1
                e_idx = select_option(
                    f"Select Reasoning Effort for {cloud_model_id}:",
                    effort_options,
                    default_index=def_idx,
                )
                chosen_eff = effort_options[e_idx][0]
                if chosen_eff != "keep":
                    reasoning_effort = chosen_eff
                else:
                    reasoning_effort = existing_reasoning_effort
                print(f"  ✓ Reasoning effort configured: {reasoning_effort}\n")
            else:
                reasoning_effort = existing_reasoning_effort or "medium"
        else:
            reasoning_effort = existing_reasoning_effort or "none"

        # Step 1c: Context & Log Compressor Strategy Selection
        existing_compressor = (existing_config.get("model") or {}).get("compressor_mode")
        compressor_mode = existing_compressor or ("local" if cloud_provider == "local" else "deterministic")
        if not non_interactive and not defaults_only and should_run_model:
            comp_options: list[tuple[str, str]] = []
            if is_already_configured and existing_compressor:
                comp_options.append(("keep", f"Use currently configured ({existing_compressor})"))
            comp_options.extend([
                ("deterministic", "Deterministic (Built-in Heuristic) — Zero RAM, <1ms latency, $0 cost [Recommended]"),
                ("cloud", f"Low-Cost Cloud Model ({cloud_provider}) — Fast API summarization"),
                ("local", "Local AI Model — Offline summarization via local LLM / Ollama"),
                ("off", "Disabled — Pass raw uncompressed traces"),
            ])
            c_idx = select_option(
                "Select Context & Log Compression Strategy:",
                comp_options,
                default_index=0,
            )
            chosen_comp = comp_options[c_idx][0]
            if chosen_comp != "keep":
                compressor_mode = chosen_comp
            print(f"  ✓ Context compressor configured: {compressor_mode}\n")

        # Step 2: Web Search Provider Selection
        if should_run_search:
            search_options: list[tuple[str, str]] = []
            if is_already_configured and existing_search:
                search_options.append(("keep", f"Use currently configured ({existing_search})"))
            search_options.extend([
                ("duckduckgo", "DuckDuckGo Search (100% Free, zero API key required, instant ready)"),
                ("tavily", "Tavily Search API (Optimized for AI agents & clean markdown extraction)"),
                ("brave", "Brave Search API (Fast, independent web search index)"),
                ("none", "Disabled"),
            ])
            s_idx = select_option(
                "Select Web Search Engine for Autonomous Research:",
                search_options,
                default_index=0,
            )
            chosen_search = search_options[s_idx][0]
            if chosen_search == "keep":
                web_search_provider = existing_search
                print(f"  ✓ Using currently configured search engine: {existing_search}\n")
            else:
                web_search_provider = chosen_search
                if web_search_provider == "tavily":
                    if not tavily_key:
                        tavily_key = prompt_secret("  Enter Tavily API Key (tvly-...): ")
                    else:
                        k_prev = f"...{tavily_key[-4:]}" if len(tavily_key) >= 4 else "configured"
                        new_t = prompt_secret(f"  Enter Tavily API Key (Press Enter to keep currently configured {k_prev}): ")
                        if new_t.strip():
                            tavily_key = new_t.strip()
                elif web_search_provider == "brave":
                    if not brave_key:
                        brave_key = prompt_secret("  Enter Brave Search API Key (BSA...): ")
                    else:
                        k_prev = f"...{brave_key[-4:]}" if len(brave_key) >= 4 else "configured"
                        new_b = prompt_secret(f"  Enter Brave Search API Key (Press Enter to keep currently configured {k_prev}): ")
                        if new_b.strip():
                            brave_key = new_b.strip()
                print()

        # Step 3: Remote Messaging & Bot Gateways
        if should_run_messaging:
            messaging_options: list[tuple[str, str]] = []
            has_existing_msg = is_already_configured and bool(existing_telegram or existing_discord or (existing_config.get("messaging")))
            if has_existing_msg:
                cfg_parts = []
                if existing_telegram:
                    cfg_parts.append("Telegram")
                if existing_discord:
                    cfg_parts.append("Discord")
                m_summary = " + ".join(cfg_parts) if cfg_parts else "Disabled / Skip"
                messaging_options.append(("keep", f"Use currently configured ({m_summary})"))

            messaging_options.extend([
                ("skip", "Skip for now (Terminal Cockpit and Web Surface only)"),
                ("telegram", "Configure Telegram Bot (Telegram bot token + allowed user IDs)"),
                ("discord", "Configure Discord Bot (Discord bot token + channel webhook)"),
                ("both", "Configure Both (Telegram + Discord)"),
            ])
            m_idx = select_option(
                "Configure Remote Messaging Gateways (Control HEX from Phone):",
                messaging_options,
                default_index=0,
            )
            chosen_msg = messaging_options[m_idx][0]
            if chosen_msg == "keep":
                print(f"  ✓ Using currently configured messaging gateways.\n")
            else:
                if chosen_msg in ("telegram", "both"):
                    if not telegram_token:
                        telegram_token = prompt_secret("  Enter Telegram Bot Token: ")
                    else:
                        k_prev = f"...{telegram_token[-4:]}" if len(telegram_token) >= 4 else "configured"
                        new_tg = prompt_secret(f"  Enter Telegram Bot Token (Press Enter to keep currently configured {k_prev}): ")
                        if new_tg.strip():
                            telegram_token = new_tg.strip()
                    raw_users = input(f"  Allowed Telegram User IDs / Names (Press Enter to keep '{telegram_allowed}'): ").strip()
                    if raw_users:
                        telegram_allowed = raw_users
                if chosen_msg in ("discord", "both"):
                    if not discord_token:
                        discord_token = prompt_secret("  Enter Discord Bot Token: ")
                    else:
                        k_prev = f"...{discord_token[-4:]}" if len(discord_token) >= 4 else "configured"
                        new_dc = prompt_secret(f"  Enter Discord Bot Token (Press Enter to keep currently configured {k_prev}): ")
                        if new_dc.strip():
                            discord_token = new_dc.strip()
                    raw_hook = input(f"  Discord Webhook URL (Press Enter to keep '{discord_webhook}'): ").strip()
                    if raw_hook:
                        discord_webhook = raw_hook
                print()

    # Write credentials securely
    creds_dict = dict(existing_creds)
    creds_dict["HEX_CLOUD_PROVIDER"] = cloud_provider
    creds_dict["HEX_CLOUD_MODEL_ID"] = cloud_model_id
    creds_dict["HEX_COMPRESSOR_MODE"] = compressor_mode
    if cloud_base_url:
        creds_dict["HEX_CLOUD_BASE_URL"] = cloud_base_url
    else:
        creds_dict.pop("HEX_CLOUD_BASE_URL", None)
    if antigravity_token:
        creds_dict["HEX_ANTIGRAVITY_TOKEN"] = antigravity_token
    if ag_cred and ag_cred.refresh_token:
        creds_dict["HEX_ANTIGRAVITY_REFRESH_TOKEN"] = ag_cred.refresh_token
    if anthropic_key:
        creds_dict["ANTHROPIC_API_KEY"] = anthropic_key
    if openai_key:
        creds_dict["OPENAI_API_KEY"] = openai_key
    if gemini_key:
        creds_dict["GEMINI_API_KEY"] = gemini_key
    if active_provider_key_var:
        if active_provider_key:
            creds_dict[active_provider_key_var] = active_provider_key
        elif cloud_provider == "custom":
            creds_dict.pop(active_provider_key_var, None)
    if reasoning_effort:
        creds_dict["HEX_REASONING_EFFORT"] = reasoning_effort
    creds_dict["HEX_WEB_SEARCH_PROVIDER"] = web_search_provider
    if tavily_key:
        creds_dict["TAVILY_API_KEY"] = tavily_key
    if brave_key:
        creds_dict["BRAVE_API_KEY"] = brave_key
    if telegram_token:
        creds_dict["HEX_TELEGRAM_BOT_TOKEN"] = telegram_token
    if telegram_allowed:
        creds_dict["HEX_TELEGRAM_ALLOWED_USERS"] = telegram_allowed
    if discord_token:
        creds_dict["HEX_DISCORD_BOT_TOKEN"] = discord_token
    if discord_webhook:
        creds_dict["HEX_DISCORD_WEBHOOK_URL"] = discord_webhook

    creds_content = ["# HEX Secure Credentials Environment File"]
    for k, v in creds_dict.items():
        if v:
            creds_content.append(f"{k}={v}")
        else:
            creds_content.append(f"{k}=")
    credentials_file.write_text("\n".join(creds_content) + "\n", encoding="utf-8")
    try:
        os.chmod(credentials_file, 0o600)
    except Exception:
        pass

    # Do not mirror global model credentials into a project. A project model is
    # an explicit override selected from within that project, not a setup side effect.

    # Storage configuration
    db_backend = (existing_config.get("storage") or {}).get("backend") or "sqlite"
    data_dir_str = (existing_config.get("storage") or {}).get("data_dir") or str(cfg_dir / "data")
    data_dir = Path(data_dir_str)
    data_dir.mkdir(parents=True, exist_ok=True)
    cow_backend = (existing_config.get("cow") or {}).get("backend") or profile.cow_backend
    sandbox_backend = (existing_config.get("sandbox") or {}).get("backend") or profile.sandbox_backend

    # Write config.yaml
    local_model_id = cloud_model_id if cloud_provider == "local" else (existing_config.get("model") or {}).get("local_model_id", "")
    cloud_base_url_line = f'  cloud_base_url: "{cloud_base_url}"\n' if cloud_base_url else ""
    reasoning_effort_line = f'  reasoning_effort: "{reasoning_effort}"\n' if reasoning_effort else ""
    extra_yaml = ""
    if blank_slate:
        extra_yaml = """agent:
  max_turns: 90
  essential_tools_only: true
telemetry: false
"""
    config_yaml = f"""# HEX Agent Configuration
version: "1.0"
model:
  profile: "{model_profile}"
  cloud_provider: "{cloud_provider}"
  compressor_mode: "{compressor_mode}"
  cloud_model_id: "{cloud_model_id}"
{cloud_base_url_line}{reasoning_effort_line}  local_model_id: "{local_model_id}"
web_search:
  provider: "{web_search_provider}"
messaging:
  telegram_enabled: {str(bool(telegram_token)).lower()}
  discord_enabled: {str(bool(discord_token)).lower()}
storage:
  backend: "{db_backend}"
  data_dir: "{data_dir}"
cow:
  backend: "{cow_backend}"
sandbox:
  backend: "{sandbox_backend}"
webhooks:
  dry_run: true
  public_base_url: "http://127.0.0.1:8420"
{extra_yaml}"""
    # Merge the wizard-managed fields over the existing config so unrelated
    # user sections (learning, retention, custom keys) survive a setup re-run.
    import yaml as _yaml

    template_data = _yaml.safe_load(config_yaml)
    if not cloud_base_url and config_file.is_file():
        try:
            existing_on_disk = parse_config_yaml(config_file)
            if isinstance(existing_on_disk.get("model"), dict) and "cloud_base_url" in existing_on_disk["model"]:
                template_data.setdefault("model", {})["cloud_base_url"] = ""
        except Exception:
            pass
    update_config_yaml(config_file, template_data, header="# HEX Agent Configuration")

    # Hydrate current running process environment immediately
    load_hex_environment(config_dir=cfg_dir, override=True)

    # Return early if specific component stage was targeted
    if is_model_stage:
        print("=" * 64)
        print("✓ Model setup completed successfully!")
        print(f"  • Primary Provider: {cloud_provider}")
        print(f"  • Selected Model:   {cloud_model_id}")
        if cloud_base_url:
            print(f"  • Endpoint URL:     {cloud_base_url}")
        print(f"  • Profile:          {model_profile}")
        print(f"  • Configuration:    {config_file}")
        print("=" * 64)
        print()
        return {
            "status": "ready",
            "stage": "model",
            "config_file": str(config_file),
            "credentials_file": str(credentials_file),
            "cloud_provider": cloud_provider,
            "cloud_model_id": cloud_model_id,
            "model": cloud_model_id,
            "reasoning_effort": reasoning_effort,
        }

    if is_search_stage:
        print("=" * 64)
        print("✓ Web search setup completed successfully!")
        print(f"  • Search Engine:    {web_search_provider}")
        print(f"  • Configuration:    {config_file}")
        print("=" * 64)
        print()
        return {
            "status": "ready",
            "stage": "search",
            "config_file": str(config_file),
            "credentials_file": str(credentials_file),
            "web_search_provider": web_search_provider,
        }

    if is_messaging_stage:
        print("=" * 64)
        print("✓ Messaging gateways setup completed successfully!")
        print(f"  • Telegram Bot:     {'Configured' if telegram_token else 'Disabled'}")
        print(f"  • Discord Bot:      {'Configured' if discord_token else 'Disabled'}")
        print(f"  • Configuration:    {config_file}")
        print("=" * 64)
        print()
        return {
            "status": "ready",
            "stage": "messaging",
            "config_file": str(config_file),
            "credentials_file": str(credentials_file),
        }

    # Initialize ledger and seed built-in skills with SkillSpector for full setup
    repo_candidate = None
    for p in Path(__file__).resolve().parents:
        if (p / "pyproject.toml").is_file():
            repo_candidate = p
            break
    if not repo_candidate:
        repo_candidate = Path(__file__).resolve().parents[2]
    workspace_root = repo_candidate if (repo_candidate / "pyproject.toml").is_file() else Path.cwd()
    orch = HarnessOrchestrator(data_dir=data_dir, default_workspace=workspace_root)
    skills_root = bundled_skills_dir()
    seeded: list[dict[str, Any]] = []
    if skills_root.is_dir():
        for sub in sorted(skills_root.iterdir()):
            if (sub / "SKILL.md").is_file():
                res = orch.scanner.scan_and_register_skill(sub)
                seeded.append(res)

    print("✓ HEX has been successfully initialized!")
    print(f"  • Configuration: {config_file}")
    print(f"  • Credentials:   {credentials_file} (chmod 0600)")
    print(f"  • Model Provider: {cloud_provider} ({cloud_model_id})")
    print(f"  • Web Search:    {web_search_provider}")
    if telegram_token:
        print("  • Telegram Bot:  Configured & ready for `hex gateway start`")
    if discord_token:
        print("  • Discord Bot:   Configured & ready for `hex gateway start`")
    print(f"  • Storage Dir:   {data_dir}")
    print(f"  • Seeded Skills: {len(seeded)} verified skills registered")
    print()
    print("Commands:")
    print("  • Start Cockpit TUI:            hex   (or hex chat)")
    print("  • Start Messaging Gateways:     hex gateway start")
    print("  • Run autonomous coding task:   hex run \"Your goal here\"")
    print()

    first_task_res: dict[str, Any] | None = None
    if first_task_beat and not non_interactive and not defaults_only:
        should_run_ft = False
        try:
            ft_choices = [
                ("yes", "Yes, run system self-test & first-task verification [Recommended]"),
                ("no", "No, skip verification and finish setup"),
            ]
            ans_idx = select_option("Run system self-test & first-task verification?", ft_choices, default_index=0)
            should_run_ft = ft_choices[ans_idx][0] == "yes"
        except Exception:
            should_run_ft = False
        if should_run_ft:
            first_task_res = run_first_task_verification(config_dir=cfg_dir)

    return {
        "status": "ready",
        "config_file": str(config_file),
        "credentials_file": str(credentials_file),
        "cloud_provider": cloud_provider,
        "cloud_model_id": cloud_model_id,
        "model": cloud_model_id,
        "reasoning_effort": reasoning_effort,
        "web_search_provider": web_search_provider,
        "data_dir": str(data_dir),
        "hardware": {
            "os": profile.os_name,
            "arch": profile.arch,
            "model": profile.machine_model,
            "ram_gb": profile.ram_gb,
            "cow": profile.cow_backend,
            "sandbox": profile.sandbox_backend,
        },
        "seeded_skills": len(seeded),
        "first_task": first_task_res,
    }
