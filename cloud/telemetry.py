"""Opt-in, privacy-bounded operational telemetry client."""

from __future__ import annotations

import math
import re
import time
import urllib.error
import urllib.parse
from collections.abc import Callable
from typing import Any

from .auth_client import HexAuthClient

EVENT_KINDS = {
    "crash_report", "model_latency", "provider_latency", "cold_start",
    "tool_failure", "client_health",
}
NUMERIC_METRICS = {"latency_ms", "duration_ms"}
INTEGER_METRICS = {"count", "attempt", "exit_code"}
PROVIDERS = {
    "anthropic", "openai", "gemini", "antigravity", "local", "mlx", "hex_gateway", "unknown",
}


class TelemetryError(RuntimeError):
    """Telemetry was rejected or could not be delivered safely."""


def validate_event(event: dict[str, Any]) -> dict[str, Any]:
    allowed = {"kind", "timestamp", "component", "version", "os", "metrics"}
    if not isinstance(event, dict) or not set(event).issubset(allowed):
        raise TelemetryError("Telemetry contains unsupported fields.")
    kind = event.get("kind")
    if kind not in EVENT_KINDS:
        raise TelemetryError("Unsupported telemetry event kind.")
    timestamp = event.get("timestamp", time.time())
    if type(timestamp) not in {int, float} or not math.isfinite(timestamp) or not 946_684_800 <= timestamp <= 4_102_444_800:
        raise TelemetryError("Telemetry timestamp is invalid.")
    component = event.get("component", "hex-core")
    version = event.get("version", "0.22.0")
    operating_system = event.get("os", "unknown")
    if not isinstance(component, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", component):
        raise TelemetryError("Telemetry component is invalid.")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}", version):
        raise TelemetryError("Telemetry version is invalid.")
    if not isinstance(operating_system, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", operating_system):
        raise TelemetryError("Telemetry operating system is invalid.")
    metrics = event.get("metrics", {})
    if not isinstance(metrics, dict) or len(metrics) > 32:
        raise TelemetryError("Telemetry metrics must be a bounded object.")
    for name, value in metrics.items():
        if name in NUMERIC_METRICS:
            if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 86_400_000:
                raise TelemetryError("Telemetry metric is not a bounded number.")
        elif name in INTEGER_METRICS:
            if type(value) is not int or not 0 <= value <= 1_000_000:
                raise TelemetryError("Telemetry metric is not a bounded integer.")
        elif name == "success":
            if type(value) is not bool:
                raise TelemetryError("Telemetry success metric must be boolean.")
        elif name == "provider":
            if not isinstance(value, str) or value not in PROVIDERS:
                raise TelemetryError("Telemetry provider is not allowlisted.")
        elif name == "error_code":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", value):
                raise TelemetryError("Telemetry error code is not sanitized.")
        else:
            raise TelemetryError("Telemetry metric is not allowlisted.")
    return {
        "kind": kind,
        "timestamp": int(timestamp),
        "component": component,
        "version": version,
        "os": operating_system,
        "metrics": dict(metrics),
    }


class TelemetryClient:
    def __init__(
        self,
        base_url: str,
        *,
        enabled: bool = False,
        access_token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"})
        ):
            raise TelemetryError("Telemetry backend URL is not allowed.")
        self.base_url = base_url.rstrip("/")
        self.enabled = enabled
        self._token_provider = access_token_provider
        self._client = HexAuthClient(self.base_url)

    def record(self, event: dict[str, Any]) -> dict[str, Any]:
        validated = validate_event(event)
        if not self.enabled:
            return {"accepted": False, "reason": "telemetry_disabled"}
        try:
            result = self._client._request_json("/v1/telemetry/events", validated, None, "POST")
        except urllib.error.HTTPError as exc:
            raise TelemetryError(f"Telemetry request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise TelemetryError("Cannot reach the HEX telemetry service.") from None
        except (ValueError, UnicodeError):
            raise TelemetryError("Telemetry service returned an invalid response.") from None
        if not isinstance(result, dict) or result.get("accepted") is not True:
            raise TelemetryError("Telemetry service returned an invalid response.")
        return {"accepted": True}

    def latency(
        self, kind: str = "model_latency", *, access_token: str | None = None
    ) -> dict[str, Any]:
        if kind not in EVENT_KINDS:
            raise TelemetryError("Unsupported telemetry event kind.")
        token = access_token or (self._token_provider() if self._token_provider else None)
        if not token:
            raise TelemetryError("Not signed in to HEX cloud.")
        try:
            result = self._client._request_json(
                "/v1/telemetry/latency?" + urllib.parse.urlencode({"kind": kind}),
                None, token, "GET",
            )
        except urllib.error.HTTPError as exc:
            raise TelemetryError(f"Telemetry request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise TelemetryError("Cannot reach the HEX telemetry service.") from None
        except (ValueError, UnicodeError):
            raise TelemetryError("Telemetry service returned an invalid response.") from None
        if not isinstance(result, dict):
            raise TelemetryError("Telemetry service returned an invalid response.")
        return result
