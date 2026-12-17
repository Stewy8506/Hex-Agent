"""Support ticket client with local secret redaction and opaque bundle references."""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
from collections.abc import Callable
from typing import Any

from .auth_client import HexAuthClient

CATEGORIES = {"bug", "billing", "security", "feedback", "other"}
_REF_RE = re.compile(
    r"^(?:r2|s3)://[A-Za-z0-9][A-Za-z0-9._-]{0,62}/"
    r"[A-Za-z0-9][A-Za-z0-9._~/-]{0,767}$"
)


class SupportError(RuntimeError):
    """Support request failed or contained unsafe content."""


def validate_bundle_ref(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _REF_RE.fullmatch(value) or ".." in value:
        raise SupportError("Diagnostic bundle reference must be an opaque r2:// or s3:// object reference.")
    return value


class SupportClient:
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
            raise SupportError("Support backend URL is not allowed.")
        self.base_url = base_url.rstrip("/")
        self._token_provider = access_token_provider
        self._client = HexAuthClient(self.base_url)

    def _request(self, path: str, body: dict[str, Any] | None, method: str) -> dict[str, Any]:
        token = self._token_provider()
        if not token:
            raise SupportError("Not signed in to HEX cloud.")
        try:
            result = self._client._request_json(path, body, token, method)
        except urllib.error.HTTPError as exc:
            raise SupportError(f"Support request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise SupportError("Cannot reach the HEX support service.") from None
        except (ValueError, UnicodeError):
            raise SupportError("Support service returned an invalid response.") from None
        if not isinstance(result, dict):
            raise SupportError("Support service returned an invalid response.")
        return result

    def create_ticket(
        self,
        category: str,
        subject: str,
        description: str,
        *,
        diagnostic_bundle_ref: str | None = None,
        incident_id: str | None = None,
    ) -> dict[str, Any]:
        if category not in CATEGORIES:
            raise SupportError("Unsupported support ticket category.")
        from harness_core.client.doctor import redact_sensitive_text

        subject = redact_sensitive_text(subject).strip()
        description = redact_sensitive_text(description).strip()
        if not subject or not description or len(subject) > 200 or len(description) > 8000:
            raise SupportError("Support subject and description must be bounded non-empty text.")
        if "```" in subject or "```" in description:
            raise SupportError("Support tickets must not contain source-code blocks.")
        if incident_id is not None and (
            not isinstance(incident_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", incident_id)
        ):
            raise SupportError("Support incident id is invalid.")
        body: dict[str, Any] = {
            "category": category,
            "subject": subject,
            "description": description,
        }
        ref = validate_bundle_ref(diagnostic_bundle_ref)
        if ref is not None:
            body["diagnostic_bundle_ref"] = ref
        if incident_id is not None:
            body["incident_id"] = incident_id
        return self._request("/v1/support/tickets", body, "POST")

    def list_tickets(self) -> list[dict[str, Any]]:
        result = self._request("/v1/support/tickets", None, "GET")
        tickets = result.get("tickets")
        if not isinstance(tickets, list) or not all(isinstance(item, dict) for item in tickets):
            raise SupportError("Support service returned an invalid ticket list.")
        return tickets
