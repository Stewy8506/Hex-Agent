"""Tests for model context resolution and formatting helpers."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from harness_core.models.model_metadata import (
    DEFAULT_CONTEXT_LENGTHS,
    DEFAULT_FALLBACK_CONTEXT,
    _catalog_key_matches,
    _longest_key_match,
    _normalize_model_version,
    format_context_tokens,
    get_model_context_length,
)


class TestCatalogMatching(unittest.TestCase):
    def test_normalize_model_version(self) -> None:
        self.assertEqual(_normalize_model_version("claude-opus-4.6"), "claude-opus-4-6")

    def test_catalog_key_matches_separator_variants(self) -> None:
        self.assertTrue(_catalog_key_matches("claude-opus-4-6", "claude-opus-4.6-20260101"))
        self.assertTrue(_catalog_key_matches("gpt-5", "openai/gpt-5-turbo"))
        self.assertFalse(_catalog_key_matches("gemini-9", "gpt-5"))

    def test_longest_key_match_wins(self) -> None:
        catalog = {"claude": 1, "claude-opus": 2, "claude-opus-5": 3}
        self.assertEqual(_longest_key_match(catalog, "claude-opus-5-2026"), ("claude-opus-5", 3))
        self.assertIsNone(_longest_key_match(catalog, "gpt"))


class TestContextResolution(unittest.TestCase):
    def test_explicit_config_wins(self) -> None:
        self.assertEqual(get_model_context_length("anything", config_context_length=4096), 4096)

    def test_live_probe_is_used(self) -> None:
        with patch(
            "harness_core.models.model_metadata.probe_local_server", return_value={"context_length": 8192}
        ) as probe:
            self.assertEqual(get_model_context_length("m", base_url="http://localhost:1234"), 8192)
            probe.assert_called_once()

    def test_probe_without_context_falls_through(self) -> None:
        with patch("harness_core.models.model_metadata.probe_local_server", return_value={"context_length": 0}), patch(
            "harness_core.models.model_metadata.lookup_models_dev_context", return_value=None
        ):
            self.assertEqual(
                get_model_context_length("unknown-model-x", base_url="http://localhost:1234"),
                DEFAULT_FALLBACK_CONTEXT,
            )

    def test_models_dev_catalog_is_used(self) -> None:
        with patch("harness_core.models.model_metadata.lookup_models_dev_context", return_value=64000):
            self.assertEqual(get_model_context_length("m"), 64000)

    def test_static_catalog_longest_match(self) -> None:
        with patch("harness_core.models.model_metadata.lookup_models_dev_context", return_value=None):
            self.assertEqual(
                get_model_context_length("claude-opus-5-20260101"), DEFAULT_CONTEXT_LENGTHS["claude-opus-5"]
            )

    def test_openrouter_prefix_is_stripped(self) -> None:
        with patch("harness_core.models.model_metadata.lookup_models_dev_context", return_value=None):
            self.assertEqual(
                get_model_context_length("openrouter/claude-opus-5"), DEFAULT_CONTEXT_LENGTHS["claude-opus-5"]
            )

    def test_fallback(self) -> None:
        with patch("harness_core.models.model_metadata.lookup_models_dev_context", return_value=None):
            self.assertEqual(get_model_context_length("totally-unknown-model"), DEFAULT_FALLBACK_CONTEXT)


class TestFormatting(unittest.TestCase):
    def test_format_context_tokens(self) -> None:
        self.assertEqual(format_context_tokens(1_048_576), "1.0M")
        self.assertEqual(format_context_tokens(256_000), "256k")
        self.assertEqual(format_context_tokens(999), "999")
