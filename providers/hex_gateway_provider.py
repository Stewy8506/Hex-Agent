"""Dormant managed inference gateway provider.

This provider is intentionally disabled unless the backend's inference gateway
is explicitly enabled (`HEX_INFERENCE_GATEWAY_ENABLED=true`); it never becomes a
fallback for local or direct BYOK providers.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .base import (
    ModelProvider,
    ModelResponse,
    ModelUsage,
    ProviderCapabilities,
    ProviderUnavailableError,
    sanitize_messages_secrets,
)


class HexGatewayProvider(ModelProvider):
    provider_id = "hex_gateway"
    model_id = "hex-gateway-v1"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        access_token_provider: Callable[[], str | None] | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        base_url = base_url or os.getenv("HEX_BACKEND_URL", "http://127.0.0.1:8787")
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"})
        ):
            raise ProviderUnavailableError("HEX inference gateway URL is not allowed.")
        self.base_url = base_url.rstrip("/")
        self._token_provider = access_token_provider
        self._timeout_seconds = timeout_seconds

    def is_available(self) -> bool:
        return os.getenv("HEX_INFERENCE_GATEWAY_ENABLED", "false").lower() in {"1", "true", "yes", "on"}

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(supports_streaming=False, max_context_window=200_000)

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 512,
        temperature: float = 0.0,
        stop_sequences: list[str] | None = None,
        **kwargs: Any,
    ) -> ModelResponse:
        if not self.is_available():
            raise ProviderUnavailableError("HEX managed inference gateway is disabled.")
        messages = [
            *([{"role": "system", "content": system_prompt}] if system_prompt else []),
            *(
                sanitize_messages_secrets(kwargs.get("messages"))
                if kwargs.get("messages") is not None
                else [{"role": "user", "content": prompt}]
            ),
        ]
        payload = {
            "model": str(kwargs.get("gateway_model") or self.model_id),
            "messages": messages,
            "stream": False,
            "max_tokens": max(1, min(int(max_tokens), 100_000)),
            "temperature": max(0.0, min(float(temperature), 2.0)),
        }
        if stop_sequences:
            payload["stop"] = [str(value)[:64] for value in stop_sequences][:8]
        prefix_cache_key = kwargs.get("prefix_cache_key")
        if isinstance(prefix_cache_key, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}", prefix_cache_key):
            payload["prefix_cache_key"] = prefix_cache_key
        token = self._token_provider() if self._token_provider else None
        if not token:
            raise ProviderUnavailableError("Not signed in to HEX cloud.")
        request = urllib.request.Request(
            self.base_url + "/v1/inference/chat/completions",
            data=json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": "Bearer " + token,
            },
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                body = response.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            raise ProviderUnavailableError(f"HEX inference gateway request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ProviderUnavailableError("Cannot reach the HEX inference gateway.") from None
        try:
            result = json.loads(body.decode("utf-8"))
            choice = result["choices"][0]
            text = str(choice["message"]["content"] or "")
            finish = str(choice.get("finish_reason") or "stop")
            usage = result.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError, UnicodeError):
            raise ProviderUnavailableError("HEX inference gateway returned an invalid response.") from None
        input_tokens = max(0, int(usage.get("prompt_tokens", 0)))
        output_tokens = max(0, int(usage.get("completion_tokens", 0)))
        return ModelResponse(
            text=text,
            model_id=str(result.get("model") or self.model_id),
            provider_id=self.provider_id,
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=max(0, int(usage.get("cached_tokens", 0))),
                cost_usd=max(0.0, float(usage.get("cost_usd", 0.0))),
            ),
            latency_ms=(time.monotonic() - started) * 1000,
            finish_reason=finish,
            raw={"prefix_cache_key": bool(prefix_cache_key)},
        )
