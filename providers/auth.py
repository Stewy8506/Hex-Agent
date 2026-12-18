"""Provider authentication: generic device-code OAuth flow.

The flow is transport-agnostic (injectable HTTP callables), so it can run
against a fake server in tests, and it stores tokens in the OS keychain through
:mod:`harness_core.storage.vault_keychain` (or an injected backend).
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 600.0


class ProviderAuthError(RuntimeError):
    """Provider authentication failed."""


class ProviderAuthExpired(ProviderAuthError):
    """The device code expired before the user completed authorization."""


class ProviderAuthDenied(ProviderAuthError):
    """The user (or provider) denied the authorization request."""


@dataclass(frozen=True)
class DeviceCode:
    """A device authorization grant returned by the provider."""

    device_code: str
    user_code: str
    verification_uri: str
    expires_in: float = 900.0
    interval: float = 5.0


class ProviderTokenStore:
    """Provider tokens in the OS keychain (service ``hex-provider``)."""

    SERVICE = "hex-provider"

    def __init__(self, keychain: Any | None = None) -> None:
        self._keychain = keychain

    def _backend(self) -> Any:
        if self._keychain is not None:
            return self._keychain
        from harness_core.storage import vault_keychain

        return vault_keychain

    def save(self, provider_id: str, token: str) -> None:
        """Persist a provider token under ``hex-provider``/``provider_id``."""
        self._backend().store_secret(self.SERVICE, provider_id, token)

    def load(self, provider_id: str) -> str | None:
        """Return the stored token, or None."""
        return self._backend().get_secret(self.SERVICE, provider_id)

    def delete(self, provider_id: str) -> bool:
        """Remove the stored token; True when gone."""
        return bool(self._backend().delete_secret(self.SERVICE, provider_id))


def http_post_form_json(url: str, form: dict[str, str], *, timeout: float = 10.0) -> dict[str, Any]:
    """POST a form-encoded body and decode the JSON response.

    OAuth error responses (400 with a JSON ``error``) are returned as data so
    the device-code poll loop can interpret ``authorization_pending``.
    """
    data = urllib.parse.urlencode(form).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read(1_000_000)
    except urllib.error.HTTPError as exc:
        payload = exc.read(1_000_000)
        try:
            decoded = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise
        if isinstance(decoded, dict) and decoded.get("error"):
            return decoded
        raise
    decoded = json.loads(payload.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ProviderAuthError(f"OAuth endpoint returned a non-object response: {url}")
    return decoded


class DeviceCodeAuthFlow:
    """Run an RFC 8628 device authorization grant and store the token."""

    def __init__(
        self,
        *,
        request_device_code: Callable[[], dict[str, Any]],
        poll_token: Callable[[str], dict[str, Any]],
        store: ProviderTokenStore | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.request_device_code = request_device_code
        self.poll_token = poll_token
        self.store = store
        self._clock = clock
        self._sleep = sleep

    def authorize(
        self,
        provider_id: str,
        *,
        on_prompt: Callable[[DeviceCode], None] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        """Request a device code, poll until authorized and return the token."""
        raw = self.request_device_code()
        try:
            code = DeviceCode(
                device_code=str(raw["device_code"]),
                user_code=str(raw["user_code"]),
                verification_uri=str(raw.get("verification_uri") or raw.get("verification_url") or ""),
                expires_in=float(raw.get("expires_in", 900)),
                interval=float(raw.get("interval", 5)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderAuthError(f"Malformed device-code response: {exc}") from exc

        if on_prompt is not None:
            on_prompt(code)

        deadline = self._clock() + min(code.expires_in, max(1.0, timeout))
        interval = max(1.0, code.interval)
        while self._clock() < deadline:
            self._sleep(interval)
            response = self.poll_token(code.device_code)
            token = response.get("access_token")
            if token:
                if self.store is not None:
                    self.store.save(provider_id, str(token))
                return str(token)
            error = str(response.get("error") or "")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5.0
                continue
            if error == "expired_token":
                raise ProviderAuthExpired(f"Device code for {provider_id!r} expired")
            if error == "access_denied":
                raise ProviderAuthDenied(f"Authorization for {provider_id!r} was denied")
            raise ProviderAuthError(f"Unexpected device authorization error: {error or response}")
        raise ProviderAuthExpired(f"Timed out waiting for {provider_id!r} authorization")
