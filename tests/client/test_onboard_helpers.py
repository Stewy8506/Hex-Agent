"""Tests for the small onboarding helpers."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from harness_core.client.onboard import _probe_antigravity_token, _prompt_custom_base_url


def _prompt(responses: list[str]) -> str:
    with patch("builtins.input", side_effect=responses), patch(
        "harness_core.client.onboard.sanitize_pasted_input", side_effect=lambda value: value
    ):
        return _prompt_custom_base_url("http://localhost:8000/v1", "Acme")


class TestPromptCustomBaseUrl(unittest.TestCase):
    def test_empty_input_uses_the_default(self) -> None:
        self.assertEqual(_prompt([""]), "http://localhost:8000/v1")

    def test_invalid_scheme_reprompts(self) -> None:
        self.assertEqual(_prompt(["not-a-url", "https://api.example/v1"]), "https://api.example/v1")

    def test_local_url_gets_v1_appended(self) -> None:
        self.assertEqual(_prompt(["http://localhost:8000", "y"]), "http://localhost:8000/v1")

    def test_local_url_kept_when_declined(self) -> None:
        self.assertEqual(_prompt(["http://localhost:8000", "n"]), "http://localhost:8000")

    def test_remote_url_untouched(self) -> None:
        self.assertEqual(_prompt(["https://api.example/v1"]), "https://api.example/v1")


class TestProbeAntigravityToken(unittest.TestCase):
    def test_empty_token_is_false_without_network(self) -> None:
        with patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(_probe_antigravity_token("  "))
            urlopen.assert_not_called()

    def test_success_status(self) -> None:
        response = MagicMock()
        response.status = 200
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=response):
            self.assertTrue(_probe_antigravity_token("token"))

    def test_error_status_and_network_failure(self) -> None:
        response = MagicMock()
        response.status = 401
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)
        with patch("urllib.request.urlopen", return_value=response):
            self.assertFalse(_probe_antigravity_token("token"))
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertFalse(_probe_antigravity_token("token"))
