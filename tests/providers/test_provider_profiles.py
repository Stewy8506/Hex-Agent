"""Behaviour tests for provider profiles: registration, precedence and discovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from harness_core.providers.profile import (
    GLOBAL_PROFILES,
    ProviderProfile,
    ProviderProfileRegistry,
    default_provider_plugins_dir,
    get_profile,
    load_provider_profiles,
    reset_provider_discovery,
)
from harness_core.providers.registry import PROVIDER_SPECS, ProviderSpec, get_provider_spec


@pytest.fixture(autouse=True)
def _clean_discovery() -> None:
    reset_provider_discovery()


def _spec(provider_id: str = "acme") -> ProviderSpec:
    return ProviderSpec(
        id=provider_id,
        name="Acme",
        category="local",
        transport="openai_chat",
        default_base_url="http://localhost:9999/v1",
        env_vars=("ACME_API_KEY",),
        default_model="acme-1",
        curated_models=(("acme-1", "Acme One"),),
        requires_api_key=False,
    )


def test_builtin_registry_covers_every_spec() -> None:
    for spec in PROVIDER_SPECS:
        profile = get_profile(spec.id)
        assert profile is not None, spec.id
        assert profile.spec is spec
        assert profile.source == "builtin"


def test_get_provider_spec_honours_registry_override() -> None:
    original = get_provider_spec("deepseek")
    assert original is not None
    override = replace(original, default_model="override-model")
    GLOBAL_PROFILES.register(ProviderProfile(spec=override, source="user"), override=True)
    try:
        assert get_provider_spec("deepseek").default_model == "override-model"
    finally:
        GLOBAL_PROFILES.unregister("deepseek")
        GLOBAL_PROFILES.register(ProviderProfile(spec=original))


def test_aliases_still_resolve_through_profiles() -> None:
    assert get_provider_spec("claude").id == "anthropic"
    assert get_provider_spec("google").id == "gemini"


def test_duplicate_registration_requires_override() -> None:
    registry = ProviderProfileRegistry()
    profile = ProviderProfile(spec=_spec(), source="user")
    registry.register(profile)
    with pytest.raises(ValueError, match="already registered"):
        registry.register(profile)
    registry.register(profile, override=True)
    assert len(registry) == 1


def test_lower_precedence_cannot_replace_higher() -> None:
    registry = ProviderProfileRegistry()
    registry.register(ProviderProfile(spec=_spec(), source="entrypoint"))
    with pytest.raises(ValueError, match="lower-precedence"):
        registry.register(ProviderProfile(spec=_spec(), source="user"), override=True)


def test_validate_rejects_unknown_source() -> None:
    with pytest.raises(ValueError, match="unknown source"):
        ProviderProfileRegistry().register(ProviderProfile(spec=_spec(), source="mystery"))


def test_hooks_delegate_and_merge() -> None:
    profile = ProviderProfile(
        spec=_spec(),
        resolve_api_key=lambda creds: "hooked-key",
        resolve_base_url=lambda creds: "http://hooked/v1",
        build_headers=lambda headers: {**headers, "X-Test": "1"},
        clamp_reasoning=lambda effort: "low" if effort == "high" else effort,
        catalog=lambda: (("acme-2", "Acme Two"), ("acme-1", "Shadowed")),
    )
    assert profile.api_key() == "hooked-key"
    assert profile.base_url() == "http://hooked/v1"
    assert profile.headers({"A": "b"})["X-Test"] == "1"
    assert profile.reasoning_effort("high") == "low"
    assert profile.models() == (("acme-1", "Acme One"), ("acme-2", "Acme Two"))


def test_default_plugins_dir_respects_hex_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEX_HOME", str(tmp_path / "home"))
    assert default_provider_plugins_dir() == tmp_path / "home" / "providers"


def test_discovery_loads_profile_module(tmp_path: Path) -> None:
    (tmp_path / "acme.py").write_text(
        "from harness_core.providers.profile import ProviderProfile\n"
        "from harness_core.providers.registry import ProviderSpec\n"
        "PROFILE = ProviderProfile(\n"
        "    spec=ProviderSpec(id='acme', name='Acme', category='local', transport='openai_chat',\n"
        "        default_base_url='http://localhost:9999/v1', env_vars=('ACME_API_KEY',)),\n"
        "    source='user', version='0.1',\n"
        ")\n",
        encoding="utf-8",
    )
    registry = ProviderProfileRegistry()
    report = load_provider_profiles(tmp_path, registry=registry)
    assert report.ok
    assert registry.get("acme").spec.name == "Acme"
    assert registry.get("acme").source == "user"

    again = load_provider_profiles(tmp_path, registry=registry)
    assert again.loaded == ()
    assert len(again.skipped) == 1


def test_discovery_supports_register_at_import(tmp_path: Path) -> None:
    (tmp_path / "beta.py").write_text(
        "from harness_core.providers.profile import ProviderProfile, register_provider\n"
        "from harness_core.providers.registry import ProviderSpec\n"
        "register_provider(ProviderProfile(\n"
        "    spec=ProviderSpec(id='beta', name='Beta', category='local', transport='openai_chat',\n"
        "        default_base_url='http://localhost:9998/v1', env_vars=()), source='user'))\n",
        encoding="utf-8",
    )
    registry = ProviderProfileRegistry()
    report = load_provider_profiles(tmp_path, registry=registry)
    assert report.ok
    assert registry.get("beta") is not None


def test_discovery_reports_broken_plugin_and_keeps_going(tmp_path: Path) -> None:
    (tmp_path / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    (tmp_path / "good.py").write_text(
        "from harness_core.providers.profile import ProviderProfile\n"
        "from harness_core.providers.registry import ProviderSpec\n"
        "PROFILE = ProviderProfile(\n"
        "    spec=ProviderSpec(id='good', name='Good', category='local', transport='openai_chat',\n"
        "        default_base_url='http://localhost:9997/v1', env_vars=()), source='user')\n",
        encoding="utf-8",
    )
    registry = ProviderProfileRegistry()
    report = load_provider_profiles(tmp_path, registry=registry)
    assert not report.ok
    assert any("broken.py" in key for key in (report.errors or {}))
    assert registry.get("good") is not None


def test_discovery_skips_private_files(tmp_path: Path) -> None:
    (tmp_path / "_helper.py").write_text("raise RuntimeError('must not load')\n", encoding="utf-8")
    report = load_provider_profiles(tmp_path, registry=ProviderProfileRegistry())
    assert report.ok
    assert report.loaded == ()


def test_concurrent_registration_is_safe() -> None:
    registry = ProviderProfileRegistry()

    def register(index: int) -> None:
        registry.register(ProviderProfile(spec=_spec(f"p{index}"), source="user"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(register, range(16)))
    assert len(registry) == 16
