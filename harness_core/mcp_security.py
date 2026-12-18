"""MCP server trust records, fingerprints and secret masking.

Trust is keyed by a server's *executable identity* (command, args, URL and the
names of env vars/headers), never by secret values: rotating a credential does
not invalidate an approval, while changing what will be executed does.

The trust store persists only non-secret metadata. OAuth tokens are referenced
by environment variable name and resolved by the caller.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

_SENSITIVE_KEY_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)
_SECRET_PLACEHOLDER_RE = re.compile(r"^\$\{secret:[a-z][a-z0-9_]{0,63}\}$")


class MCPUntrustedServerError(PermissionError):
    """The MCP server configuration has not been approved on this machine."""


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def server_fingerprint(server_config: dict[str, Any] | None) -> str:
    """Stable digest of a server's executable identity (secret values excluded)."""
    config = server_config or {}
    env = config.get("env") if isinstance(config.get("env"), dict) else {}
    headers = config.get("headers") if isinstance(config.get("headers"), dict) else {}
    identity = {
        "command": config.get("command"),
        "args": list(config.get("args") or []),
        "url": config.get("url") or config.get("endpoint_url"),
        "env_keys": sorted(env),
        "header_keys": sorted(headers),
    }
    return hashlib.sha256(_canonical_json(identity).encode("utf-8")).hexdigest()


def mask_secrets(values: dict[str, Any] | None) -> dict[str, Any]:
    """Return a copy with credential-looking values masked for display."""
    masked: dict[str, Any] = {}
    for key, value in (values or {}).items():
        if isinstance(value, str) and _SECRET_PLACEHOLDER_RE.fullmatch(value):
            masked[key] = value
        elif _SENSITIVE_KEY_RE.search(str(key)):
            masked[key] = "***"
        else:
            masked[key] = value
    return masked


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class MCPTrustRecord:
    """One approved MCP server configuration."""

    server_id: str
    fingerprint: str
    approved_at: str
    allowed_tools: tuple[str, ...] | None = None
    oauth_token_env: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "fingerprint": self.fingerprint,
            "approved_at": self.approved_at,
            "allowed_tools": list(self.allowed_tools) if self.allowed_tools is not None else None,
            "oauth_token_env": self.oauth_token_env,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MCPTrustRecord:
        tools = data.get("allowed_tools")
        return cls(
            server_id=str(data.get("server_id", "")),
            fingerprint=str(data.get("fingerprint", "")),
            approved_at=str(data.get("approved_at", "")),
            allowed_tools=tuple(str(item) for item in tools) if isinstance(tools, list) else None,
            oauth_token_env=str(data.get("oauth_token_env", "")),
        )


class MCPTrustStore:
    """Thread-safe JSON-backed trust store with fail-closed reads."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, MCPTrustRecord] = self._load()

    def _load(self) -> dict[str, MCPTrustRecord]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable MCP trust store %s (treating all as untrusted): %s", self.path, exc)
            return {}
        records: dict[str, MCPTrustRecord] = {}
        if isinstance(raw, dict):
            for server_id, item in raw.items():
                if isinstance(item, dict):
                    records[str(server_id)] = MCPTrustRecord.from_dict(item)
        return records

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {server_id: record.to_dict() for server_id, record in sorted(self._records.items())}
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.path)

    def get(self, server_id: str) -> MCPTrustRecord | None:
        with self._lock:
            return self._records.get(server_id)

    def is_trusted(self, server_id: str, fingerprint: str) -> bool:
        record = self.get(server_id)
        return record is not None and record.fingerprint == fingerprint

    def trust(
        self,
        server_id: str,
        fingerprint: str,
        *,
        allowed_tools: tuple[str, ...] | list[str] | None = None,
        oauth_token_env: str = "",
    ) -> MCPTrustRecord:
        """Approve (or re-approve) a server configuration."""
        if not server_id or not fingerprint:
            raise ValueError("server_id and fingerprint are required")
        record = MCPTrustRecord(
            server_id=server_id,
            fingerprint=fingerprint,
            approved_at=_now(),
            allowed_tools=tuple(allowed_tools) if allowed_tools is not None else None,
            oauth_token_env=oauth_token_env,
        )
        with self._lock:
            self._records[server_id] = record
            self._save()
        return record

    def revoke(self, server_id: str) -> bool:
        with self._lock:
            if self._records.pop(server_id, None) is None:
                return False
            self._save()
            return True

    def list(self) -> list[MCPTrustRecord]:
        with self._lock:
            return list(self._records.values())

    def require_trusted(self, server_id: str, server_config: dict[str, Any] | None) -> MCPTrustRecord:
        """Return the trust record or raise; a changed fingerprint is untrusted."""
        fingerprint = server_fingerprint(server_config)
        record = self.get(server_id)
        if record is None or record.fingerprint != fingerprint:
            raise MCPUntrustedServerError(
                f"MCP server {server_id!r} is not trusted on this machine "
                f"(fingerprint {fingerprint[:12]}); approve it with MCPTrustStore.trust(...) "
                "before starting it (see docs/guides/EXTENSIONS.md)"
            )
        return record


class MCPBudgetExceeded(RuntimeError):
    """An MCP server exceeded its configured call budget."""


class MCPSpendLimiter:
    """Per-server call budget over a sliding window (thread-safe)."""

    def __init__(
        self,
        limit: int = 100,
        window_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if int(limit) < 1:
            raise ValueError("limit must be >= 1")
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._calls: dict[str, deque[float]] = {}

    def _trim(self, server_id: str, now: float) -> deque[float]:
        calls = self._calls.setdefault(server_id, deque())
        while calls and now - calls[0] >= self.window_seconds:
            calls.popleft()
        return calls

    def allow(self, server_id: str) -> bool:
        """Reserve one call when under the budget; False when exhausted."""
        with self._lock:
            now = self._clock()
            calls = self._trim(server_id, now)
            if len(calls) >= self.limit:
                return False
            calls.append(now)
            return True

    def remaining(self, server_id: str) -> int:
        with self._lock:
            calls = self._trim(server_id, self._clock())
            return max(0, self.limit - len(calls))

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            now = self._clock()
            return {server: max(0, self.limit - len(self._trim(server, now))) for server in self._calls}


class MCPOAuthTokenProvider:
    """Bearer token for an MCP HTTP server: keychain storage plus refresh.

    The token bundle ``{access_token, refresh_token, expires_at}`` is stored in
    the OS keychain under ``mcp-oauth``/``<server_id>``. An expired access token
    is refreshed through an injectable HTTP callable and stored again.
    """

    SERVICE = "mcp-oauth"

    def __init__(
        self,
        server_id: str,
        *,
        token_endpoint: str = "",
        client_id: str = "",
        keychain: Any | None = None,
        http_post: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.time,
        refresh_margin: float = 60.0,
    ) -> None:
        self.server_id = server_id
        self.token_endpoint = token_endpoint
        self.client_id = client_id
        self._keychain = keychain
        self._http_post = http_post
        self._clock = clock
        self.refresh_margin = float(refresh_margin)

    def _backend(self) -> Any:
        if self._keychain is not None:
            return self._keychain
        from harness_core.storage import vault_keychain

        return vault_keychain

    def _load(self) -> dict[str, Any]:
        raw = self._backend().get_secret(self.SERVICE, self.server_id)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Discarding unreadable MCP OAuth bundle for %s", self.server_id)
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, bundle: dict[str, Any]) -> None:
        self._backend().store_secret(self.SERVICE, self.server_id, json.dumps(bundle))

    def store(self, access_token: str, *, refresh_token: str = "", expires_at: float = 0.0) -> None:
        """Persist a token bundle (e.g. after an interactive authorization)."""
        self._save({"access_token": str(access_token), "refresh_token": str(refresh_token), "expires_at": float(expires_at)})

    def token(self) -> str | None:
        """Return a valid access token, refreshing it when near expiry."""
        bundle = self._load()
        access = str(bundle.get("access_token") or "")
        expires_at = float(bundle.get("expires_at") or 0.0)
        if access and (not expires_at or expires_at - self._clock() > self.refresh_margin):
            return access
        return self.refresh()

    def refresh(self) -> str | None:
        """Exchange the stored refresh token for a new access token."""
        bundle = self._load()
        refresh_token = str(bundle.get("refresh_token") or "")
        if not self.token_endpoint or not refresh_token or self._http_post is None:
            return None
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client_id,
        }
        response = self._http_post(self.token_endpoint, form)
        access = str(response.get("access_token") or "")
        if not access:
            raise ValueError("token endpoint returned no access_token")
        expires_in = float(response.get("expires_in") or 0)
        self._save(
            {
                "access_token": access,
                "refresh_token": str(response.get("refresh_token") or refresh_token),
                "expires_at": self._clock() + expires_in if expires_in else 0.0,
            }
        )
        return access
