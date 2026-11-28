"""Credential-safe client for hex-backend integration connectors and OAuth flows.

Provider tokens are encrypted server-side and are never returned to clients;
this client only drives the connect/rotate/health lifecycle and exposes the
signed catalogue so connectors (gateways, OAuth integrations) can enumerate
what the backend supports.
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
from collections.abc import Callable
from typing import Any

from .auth_client import HexAuthClient


class IntegrationError(RuntimeError):
    """An integrations request failed without exposing credentials or bodies."""


PROVIDER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
INTEGRATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SCOPE_PATTERN = re.compile(r"^[A-Za-z0-9_.:/ -]{1,128}$")
_MAX_SCOPES = 16
_MAX_TOKEN_CHARS = 8192
_CALLBACK_QUERY_LIMITS = {"code": 512, "state": 512}


def validate_provider(value: Any) -> str:
    if not isinstance(value, str) or not PROVIDER_ID_PATTERN.fullmatch(value):
        raise ValueError("Integration provider must be a short lowercase identifier.")
    return value


def validate_integration_id(value: Any) -> str:
    if not isinstance(value, str) or not INTEGRATION_ID_PATTERN.fullmatch(value):
        raise ValueError("Integration id is malformed.")
    return value


def validate_scopes(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > _MAX_SCOPES:
        raise ValueError(f"Scope list must hold at most {_MAX_SCOPES} scopes.")
    return [
        scope if isinstance(scope, str) and SCOPE_PATTERN.fullmatch(scope)
        else _invalid_scope(scope)
        for scope in value
    ]


def _invalid_scope(scope: Any) -> str:
    raise ValueError("OAuth scopes must be short printable identifiers.")


def validate_client_token(value: Any, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_TOKEN_CHARS
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError(f"Integration {label} is malformed.")
    return value


def validate_callback_value(value: Any, label: str) -> str:
    limit = _CALLBACK_QUERY_LIMITS[label]
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"OAuth {label} is malformed.")
    return value


class IntegrationsClient:
    """Thin stdlib client over the hex-backend `/v1/integrations` surface."""

    def __init__(
        self,
        base_url: str,
        *,
        access_token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Invalid hex-backend base URL.")
        self.base_url = base_url.rstrip("/")
        self._access_token_provider = access_token_provider
        self._client = HexAuthClient(self.base_url)

    def _request(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str = "POST",
        timeout: float = 10,
    ) -> dict[str, Any] | None:
        if not self._access_token_provider:
            raise IntegrationError("No cloud account session configured.")
        token = self._access_token_provider()
        if not token:
            raise IntegrationError("Not signed in to HEX cloud.")
        try:
            return self._client._request_json(path, body, token, method, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise IntegrationError(
                f"Integrations request failed (HTTP {exc.code})."
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise IntegrationError("Cannot reach the HEX integrations service.") from None
        except (ValueError, UnicodeError):
            raise IntegrationError(
                "Integrations service returned an invalid response."
            ) from None

    def catalogue(self) -> list[dict[str, Any]]:
        result = self._request("/v1/integrations/catalogue", None, method="GET")
        providers = (result or {}).get("providers")
        if not isinstance(providers, list):
            raise IntegrationError("Integrations catalogue is malformed.")
        return [entry for entry in providers if isinstance(entry, dict)]

    def start_oauth(self, provider: str, scopes: list[str] | None = None) -> dict[str, Any]:
        provider = validate_provider(provider)
        body: dict[str, Any] = {}
        scopes = validate_scopes(scopes)
        if scopes is not None:
            body["scopes"] = scopes
        result = self._request(f"/v1/integrations/{provider}/oauth/start", body)
        if not result or not isinstance(result.get("authorize_url"), str):
            raise IntegrationError("OAuth start response is malformed.")
        return result

    def complete_oauth(self, provider: str, code: str, state: str) -> dict[str, Any]:
        provider = validate_provider(provider)
        code = validate_callback_value(code, "code")
        state = validate_callback_value(state, "state")
        query = urllib.parse.urlencode({"code": code, "state": state})
        result = self._request(
            f"/v1/integrations/{provider}/oauth/callback?{query}", None, method="GET"
        )
        if not isinstance(result, dict):
            raise IntegrationError("OAuth callback response is malformed.")
        return result

    def connect(
        self,
        provider: str,
        access_token: str,
        *,
        scopes: list[str] | None = None,
        external_account: str | None = None,
        refresh_token: str | None = None,
        expires_in: int | None = None,
    ) -> dict[str, Any]:
        provider = validate_provider(provider)
        body: dict[str, Any] = {
            "access_token": validate_client_token(access_token, "access token"),
        }
        scopes = validate_scopes(scopes)
        if scopes is not None:
            body["scopes"] = scopes
        if external_account is not None:
            if not isinstance(external_account, str) or len(external_account) > 256:
                raise ValueError("Integration external account is malformed.")
            body["external_account"] = external_account
        if refresh_token is not None:
            body["refresh_token"] = validate_client_token(refresh_token, "refresh token")
        if expires_in is not None:
            if type(expires_in) is not int or not 0 <= expires_in <= 86_400_000:
                raise ValueError("Integration token expiry is malformed.")
            body["expires_in"] = expires_in
        result = self._request(f"/v1/integrations/{provider}/connect", body)
        if not isinstance(result, dict) or "integration_id" not in result:
            raise IntegrationError("Integration connect response is malformed.")
        return result

    def list_integrations(self) -> list[dict[str, Any]]:
        result = self._request("/v1/integrations", None, method="GET")
        records = (result or {}).get("integrations")
        if not isinstance(records, list):
            raise IntegrationError("Integration list response is malformed.")
        return [entry for entry in records if isinstance(entry, dict)]

    def rotate(
        self,
        integration_id: str,
        access_token: str,
        *,
        refresh_token: str | None = None,
        expires_in: int | None = None,
    ) -> dict[str, Any]:
        integration_id = validate_integration_id(integration_id)
        body: dict[str, Any] = {
            "access_token": validate_client_token(access_token, "access token"),
        }
        if refresh_token is not None:
            body["refresh_token"] = validate_client_token(refresh_token, "refresh token")
        if expires_in is not None:
            if type(expires_in) is not int or not 0 <= expires_in <= 86_400_000:
                raise ValueError("Integration token expiry is malformed.")
            body["expires_in"] = expires_in
        result = self._request(f"/v1/integrations/{integration_id}/rotate", body)
        if not isinstance(result, dict):
            raise IntegrationError("Integration rotate response is malformed.")
        return result

    def health(self, integration_id: str) -> dict[str, Any]:
        integration_id = validate_integration_id(integration_id)
        result = self._request(
            f"/v1/integrations/{integration_id}/health", None, method="GET"
        )
        if not isinstance(result, dict):
            raise IntegrationError("Integration health response is malformed.")
        return result

    def disconnect(self, integration_id: str) -> bool:
        integration_id = validate_integration_id(integration_id)
        result = self._request(
            f"/v1/integrations/{integration_id}", None, method="DELETE"
        )
        return bool((result or {}).get("disconnected", True))
