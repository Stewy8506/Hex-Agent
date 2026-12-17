"""Notification preference client for the HEX control plane."""

from __future__ import annotations

import urllib.error
import urllib.parse
from collections.abc import Callable
from typing import Any

from .auth_client import HexAuthClient

CATEGORIES = {
    "billing", "quota", "update", "security", "task",
    "provider_outage", "team_failover", "account",
}
NON_DISABLEABLE = {"security", "billing"}


class NotificationError(RuntimeError):
    """Notification preference update failed."""


class NotificationClient:
    def __init__(
        self,
        base_url: str,
        *,
        access_token_provider: Callable[[], str | None],
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"})
        ):
            raise NotificationError("Notification backend URL is not allowed.")
        self.base_url = base_url.rstrip("/")
        self._token_provider = access_token_provider
        self._client = HexAuthClient(self.base_url)

    def set_preference(self, category: str, enabled: bool) -> dict[str, Any]:
        if category not in CATEGORIES:
            raise NotificationError("Unknown notification category.")
        if type(enabled) is not bool:
            raise NotificationError("Notification preference must be boolean.")
        if not enabled and category in NON_DISABLEABLE:
            raise NotificationError("Security and billing notifications cannot be disabled.")
        token = self._token_provider()
        if not token:
            raise NotificationError("Not signed in to HEX cloud.")
        try:
            result = self._client._request_json(
                f"/v1/notifications/preferences/{urllib.parse.quote(category, safe='')}",
                {"enabled": enabled}, token, "PUT",
            )
        except urllib.error.HTTPError as exc:
            raise NotificationError(f"Notification request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise NotificationError("Cannot reach the HEX notification service.") from None
        except (ValueError, UnicodeError):
            raise NotificationError("Notification service returned an invalid response.") from None
        if not isinstance(result, dict):
            raise NotificationError("Notification service returned an invalid response.")
        return result
