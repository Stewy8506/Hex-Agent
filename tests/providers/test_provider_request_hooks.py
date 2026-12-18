"""Tests that the provider request path uses ProviderProfile hooks."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from harness_core.providers.cloud_provider import CloudModelProvider
from harness_core.providers.profile import GLOBAL_PROFILES, ProviderProfile, get_profile


class _TempProfile:
    """Override a built-in profile with hooks for the duration of a test."""

    def __init__(self, provider_id: str, **hooks) -> None:
        self.provider_id = provider_id
        self.hooks = hooks
        self.original = None

    def __enter__(self) -> _TempProfile:
        self.original = get_profile(self.provider_id)
        assert self.original is not None
        GLOBAL_PROFILES.register(
            ProviderProfile(spec=self.original.spec, source="user", **self.hooks), override=True
        )
        return self

    def __exit__(self, *exc_info: object) -> bool:
        GLOBAL_PROFILES.unregister(self.provider_id)
        GLOBAL_PROFILES.register(self.original)
        return False


class TestBuiltinHooks(unittest.TestCase):
    def test_openrouter_attribution_headers(self) -> None:
        headers = get_profile("openrouter").headers({"X-Extra": "1"})
        self.assertEqual(headers["X-Title"], "HEX")
        self.assertEqual(headers["HTTP-Referer"], "https://anvv.tech")
        self.assertEqual(headers["X-Extra"], "1")

    def test_local_catalog_uses_live_discovery(self) -> None:
        with patch(
            "harness_core.providers.cloud_provider.fetch_available_models",
            return_value=[("llama3", "Llama 3")],
        ):
            models = dict(get_profile("ollama").models())
        self.assertEqual(models["llama3"], "Llama 3")

    def test_local_catalog_degrades_on_probe_failure(self) -> None:
        profile = get_profile("ollama")
        with patch(
            "harness_core.providers.cloud_provider.fetch_available_models",
            side_effect=RuntimeError("offline"),
        ):
            self.assertEqual(profile.models(), profile.spec.curated_models)

    def test_reasoning_clamp_uses_supported_efforts(self) -> None:
        from harness_core.core.reasoning_effort import get_provider_supported_efforts

        profile = get_profile("anthropic")
        self.assertIsNone(profile.reasoning_effort(None))
        supported = get_provider_supported_efforts("anthropic")
        if supported:
            self.assertIn(profile.reasoning_effort("ultra-extreme"), supported)


class TestRequestPathUsesProfile(unittest.TestCase):
    def test_base_url_hook(self) -> None:
        with _TempProfile("groq", resolve_base_url=lambda creds: "https://hooked.example/v1"):
            provider = CloudModelProvider(provider_type="groq", api_key="test-key")
            self.assertEqual(provider.base_url, "https://hooked.example/v1")

    def test_api_key_hook(self) -> None:
        with _TempProfile("groq", resolve_api_key=lambda creds: "hooked-key"):
            provider = CloudModelProvider(provider_type="groq")
            self.assertEqual(provider.api_key, "hooked-key")

    def test_headers_hook_reaches_request(self) -> None:
        with _TempProfile("groq", build_headers=lambda headers: {**headers, "X-Hooked": "1"}):
            provider = CloudModelProvider(provider_type="groq", api_key="k")
            _, headers, _ = provider._build_request(
                "hi", messages=[{"role": "user", "content": "hi"}]
            )
            self.assertEqual(headers.get("X-Hooked"), "1")
