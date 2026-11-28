"""Dormant HEX managed inference gateway provider tests."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from harness_core.providers.base import ProviderUnavailableError
from harness_core.providers.hex_gateway_provider import HexGatewayProvider


RESPONSE = json.dumps({
    "model": "hex-gateway-v1",
    "choices": [{"message": {"content": "gateway answer"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 12, "completion_tokens": 4, "cached_tokens": 3},
}).encode()


class HexGatewayProviderTests(unittest.TestCase):
    def test_gateway_is_dormant_and_never_leaks_token_or_invalid_cache_keys(self) -> None:
        provider = HexGatewayProvider(
            base_url="https://backend.example", access_token_provider=lambda: "token"
        )
        self.assertFalse(provider.is_available())
        with patch("harness_core.providers.hex_gateway_provider.urllib.request.urlopen") as urlopen:
            with self.assertRaisesRegex(ProviderUnavailableError, "disabled"):
                provider.generate("hello")
            urlopen.assert_not_called()

        with patch.dict("os.environ", {"HEX_INFERENCE_GATEWAY_ENABLED": "true"}):
            with patch(
                "harness_core.providers.hex_gateway_provider.urllib.request.urlopen"
            ) as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = RESPONSE
                provider.generate(
                    "hello",
                    system_prompt="Be concise",
                    prefix_cache_key="cache-key-1",
                )
                request = urlopen.call_args.args[0]
                body = json.loads(request.data)
                self.assertEqual(request.get_header("Authorization"), "Bearer token")
                self.assertNotIn("token", request.full_url)
                self.assertEqual(body["prefix_cache_key"], "cache-key-1")
                self.assertEqual(body["messages"][0]["role"], "system")
                self.assertEqual(body["messages"][1]["role"], "user")

        with patch.dict("os.environ", {"HEX_INFERENCE_GATEWAY_ENABLED": "true"}):
            with patch(
                "harness_core.providers.hex_gateway_provider.urllib.request.urlopen"
            ) as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = RESPONSE
                provider.generate("hello", prefix_cache_key="not valid!")
                body = json.loads(urlopen.call_args.args[0].data)
                self.assertNotIn("prefix_cache_key", body)

    def test_messages_are_sanitized_and_responses_are_typed(self) -> None:
        provider = HexGatewayProvider(
            base_url="https://backend.example", access_token_provider=lambda: "token"
        )
        secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
        with patch.dict("os.environ", {"HEX_INFERENCE_GATEWAY_ENABLED": "true"}):
            with patch(
                "harness_core.providers.hex_gateway_provider.urllib.request.urlopen"
            ) as urlopen:
                urlopen.return_value.__enter__.return_value.read.return_value = RESPONSE
                response = provider.generate(
                    "hello",
                    messages=[{"role": "user", "content": f"use {secret}"}],
                )
        body = json.loads(urlopen.call_args.args[0].data)
        self.assertNotIn(secret, json.dumps(body))
        self.assertIn("[REDACTED_SECRET]", body["messages"][0]["content"])
        self.assertEqual(response.text, "gateway answer")
        self.assertEqual(response.usage.input_tokens, 12)
        self.assertEqual(response.usage.output_tokens, 4)
        self.assertEqual(response.usage.cached_input_tokens, 3)


if __name__ == "__main__":
    unittest.main()
