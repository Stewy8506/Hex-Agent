"""Credential-safe clients for encrypted cloud tasks and fenced worker lifecycle."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any

from .auth_client import HexAuthClient


class CloudTaskError(RuntimeError):
    """A cloud-task request failed without exposing credentials or response bodies."""


ENCRYPTED_REF_PATTERN = re.compile(
    r"^(?:r2|s3)://[A-Za-z0-9][A-Za-z0-9._-]{0,62}/"
    r"[A-Za-z0-9][A-Za-z0-9._~/-]{0,767}$"
)
ACTIVE_STATES = {"PLANNING", "SPECULATING", "RUNNING", "VERIFYING"}
SAFE_ERROR_CODES = {
    "WORKER_ERROR",
    "TIMEOUT",
    "WORKER_RELEASED",
    "INVALID_CHECKPOINT",
    "RESOURCE_LIMIT",
}
WORKER_KEY_ACCOUNT = "cloud_worker_api_key"


def validate_encrypted_ref(value: str, field_name: str = "reference") -> str:
    if not isinstance(value, str) or not ENCRYPTED_REF_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid encrypted {field_name}; expected an opaque r2:// or s3:// reference.")
    if "//" in value.split("://", 1)[1] or any(part == ".." for part in value.split("/")):
        raise ValueError(f"Invalid encrypted {field_name}.")
    return value


def validate_task_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("Invalid cloud task id.")
    return value


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}.")
    return value


def _worker_key(value: str) -> str:
    if not isinstance(value, str) or not 16 <= len(value) <= 4096 or any(c.isspace() for c in value):
        raise ValueError("Invalid worker API key.")
    return value


def store_worker_api_key(api_key: str, *, store: Any | None = None) -> None:
    from .session import KEYCHAIN_SERVICE, KeychainSecretStore

    secret_store = store if store is not None else KeychainSecretStore()
    secret_store.store(KEYCHAIN_SERVICE, WORKER_KEY_ACCOUNT, _worker_key(api_key))


def load_worker_api_key(*, store: Any | None = None) -> str | None:
    from .session import KEYCHAIN_SERVICE, KeychainSecretStore

    secret_store = store if store is not None else KeychainSecretStore()
    value = secret_store.get(KEYCHAIN_SERVICE, WORKER_KEY_ACCOUNT)
    return _worker_key(value) if value else None


def clear_worker_api_key(*, store: Any | None = None) -> None:
    from .session import KEYCHAIN_SERVICE, KeychainSecretStore

    secret_store = store if store is not None else KeychainSecretStore()
    secret_store.delete(KEYCHAIN_SERVICE, WORKER_KEY_ACCOUNT)


class CloudTaskClient:
    """Thin stdlib client; payload and result objects stay in encrypted storage."""

    def __init__(
        self,
        base_url: str,
        *,
        access_token_provider: Callable[[], str | None] | None = None,
        worker_api_key: str | None = None,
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
        self._worker_api_key = _worker_key(worker_api_key) if worker_api_key else None
        self._client = HexAuthClient(self.base_url)

    def _request(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str = "POST",
        worker: bool = False,
        timeout: float = 10,
    ) -> dict[str, Any] | None:
        if worker:
            if not self._worker_api_key:
                raise CloudTaskError("No worker API key configured.")
            token, api_key = None, self._worker_api_key
        else:
            if not self._access_token_provider:
                raise CloudTaskError("No cloud account session configured.")
            token = self._access_token_provider()
            if not token:
                raise CloudTaskError("Not signed in to HEX cloud.")
            api_key = None
        try:
            return self._client._request_json(
                path, body, token, method, api_key=api_key, timeout=timeout
            )
        except urllib.error.HTTPError as exc:
            raise CloudTaskError(f"Cloud task request failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise CloudTaskError("Cannot reach the HEX cloud task service.") from None
        except (ValueError, UnicodeError, json.JSONDecodeError):
            raise CloudTaskError("Cloud task service returned an invalid response.") from None

    def submit_task(
        self,
        encrypted_payload_ref: str,
        *,
        priority: str = "standard",
        max_wall_seconds: int = 900,
        max_tokens: int = 200_000,
        max_retries: int = 2,
        result_ttl_seconds: int = 86400,
        max_cpu_seconds: int = 3600,
        max_memory_mb: int = 4096,
        max_disk_mb: int = 4096,
        allow_network: bool = False,
    ) -> dict[str, Any]:
        if priority not in {"interactive", "standard", "batch"}:
            raise ValueError("Invalid task priority.")
        if not isinstance(allow_network, bool):
            raise ValueError("allow_network must be a boolean.")
        body = {
            "encrypted_payload_ref": validate_encrypted_ref(encrypted_payload_ref, "payload reference"),
            "priority": priority,
            "max_wall_seconds": _bounded_int(max_wall_seconds, "max_wall_seconds", 1, 3600),
            "max_tokens": _bounded_int(max_tokens, "max_tokens", 1, 10_000_000),
            "max_retries": _bounded_int(max_retries, "max_retries", 0, 10),
            "result_ttl_seconds": _bounded_int(result_ttl_seconds, "result_ttl_seconds", 60, 604800),
            "max_cpu_seconds": _bounded_int(max_cpu_seconds, "max_cpu_seconds", 1, 3600),
            "max_memory_mb": _bounded_int(max_memory_mb, "max_memory_mb", 64, 65536),
            "max_disk_mb": _bounded_int(max_disk_mb, "max_disk_mb", 64, 65536),
            "allow_network": allow_network,
        }
        return self._require_object(self._request("/v1/cloud-tasks", body))

    def list_tasks(self) -> list[dict[str, Any]]:
        response = self._require_object(self._request("/v1/cloud-tasks", method="GET"))
        tasks = response.get("tasks")
        if not isinstance(tasks, list) or not all(isinstance(task, dict) for task in tasks):
            raise CloudTaskError("Cloud task service returned an invalid task list.")
        return tasks

    def get_task(self, task_id: str) -> dict[str, Any]:
        task_id = validate_task_id(task_id)
        return self._require_object(self._request(f"/v1/cloud-tasks/{task_id}", method="GET"))

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        task_id = validate_task_id(task_id)
        return self._require_object(self._request(f"/v1/cloud-tasks/{task_id}/cancel", {}))

    def iter_task_events(self, *, max_seconds: int = 300) -> Iterator[dict[str, Any]]:
        max_seconds = _bounded_int(max_seconds, "max_seconds", 1, 300)
        token = self._access_token_provider() if self._access_token_provider else None
        if not token:
            raise CloudTaskError("Not signed in to HEX cloud.")
        try:
            events = self._client._iter_sse(
                f"/v1/cloud-tasks/events?max_seconds={max_seconds}",
                access_token=token,
                timeout=min(35, max_seconds + 5),
                max_seconds=max_seconds,
            )
            for event_name, data in events:
                if event_name != "task.state":
                    continue
                try:
                    payload = json.loads(data)
                except (ValueError, UnicodeError):
                    raise CloudTaskError("Cloud task service returned an invalid event.") from None
                if not isinstance(payload, dict):
                    raise CloudTaskError("Cloud task service returned an invalid event.")
                allowed = ("task_id", "status", "priority", "attempt", "tokens_used", "updated_at")
                event = {key: payload[key] for key in allowed if key in payload}
                if not {"task_id", "status", "updated_at"}.issubset(event):
                    raise CloudTaskError("Cloud task service returned an invalid event.")
                validate_task_id(str(event["task_id"]))
                yield event
        except urllib.error.HTTPError as exc:
            raise CloudTaskError(f"Cloud task stream failed (HTTP {exc.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise CloudTaskError("Cloud task event stream ended unexpectedly.") from None
        except (ValueError, UnicodeError) as exc:
            if isinstance(exc, CloudTaskError):
                raise
            raise CloudTaskError("Cloud task service returned an invalid event.") from None

    def create_worker_key(
        self,
        name: str,
        *,
        ttl_seconds: int | None = None,
        monthly_quota: int = 10_000,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            raise ValueError("Worker key name is required (at most 128 characters).")
        body: dict[str, Any] = {
            "name": name.strip(),
            "scopes": ["tasks:claim"],
            "environment": "live",
            "monthly_quota": _bounded_int(monthly_quota, "monthly_quota", 1, 2_147_483_647),
        }
        if ttl_seconds is not None:
            body["ttl_seconds"] = _bounded_int(ttl_seconds, "ttl_seconds", 1, 2_147_483_647)
        response = self._require_object(self._request("/v1/developer/api-keys", body))
        _worker_key(str(response.get("api_key", "")))
        return response

    def claim_task(self, *, lease_seconds: int = 30) -> dict[str, Any] | None:
        lease_seconds = _bounded_int(lease_seconds, "lease_seconds", 5, 120)
        response = self._request(
            "/v1/cloud-workers/tasks/claim", {"lease_seconds": lease_seconds}, worker=True
        )
        if response is None:
            return None
        task = response.get("task")
        return task if isinstance(task, dict) else self._invalid()

    def get_worker_task(self, task_id: str) -> dict[str, Any]:
        task_id = validate_task_id(task_id)
        return self._require_object(
            self._request(f"/v1/cloud-workers/tasks/{task_id}", method="GET", worker=True)
        )

    def heartbeat_task(
        self, task_id: str, status: str = "RUNNING", *, lease_seconds: int = 30
    ) -> dict[str, Any]:
        if status not in ACTIVE_STATES:
            raise ValueError("Invalid active worker state.")
        return self._require_object(self._request(
            f"/v1/cloud-workers/tasks/{validate_task_id(task_id)}/heartbeat",
            {"status": status, "lease_seconds": _bounded_int(lease_seconds, "lease_seconds", 5, 120)},
            worker=True,
        ))

    def checkpoint_task(self, task_id: str, encrypted_checkpoint_ref: str) -> dict[str, Any]:
        return self._require_object(self._request(
            f"/v1/cloud-workers/tasks/{validate_task_id(task_id)}/checkpoint",
            {"encrypted_checkpoint_ref": validate_encrypted_ref(encrypted_checkpoint_ref, "checkpoint reference")},
            worker=True,
        ))

    def complete_task(
        self, task_id: str, encrypted_result_ref: str, *, tokens_used: int = 0
    ) -> dict[str, Any]:
        return self._require_object(self._request(
            f"/v1/cloud-workers/tasks/{validate_task_id(task_id)}/complete",
            {
                "encrypted_result_ref": validate_encrypted_ref(encrypted_result_ref, "result reference"),
                "tokens_used": _bounded_int(tokens_used, "tokens_used", 0, 100_000_000),
            },
            worker=True,
        ))

    def fail_task(self, task_id: str, error_code: str = "WORKER_ERROR") -> dict[str, Any]:
        if error_code not in SAFE_ERROR_CODES:
            raise ValueError("Invalid safe worker error code.")
        return self._require_object(self._request(
            f"/v1/cloud-workers/tasks/{validate_task_id(task_id)}/fail",
            {"error_code": error_code},
            worker=True,
        ))

    def release_task(self, task_id: str) -> dict[str, Any]:
        return self._require_object(self._request(
            f"/v1/cloud-workers/tasks/{validate_task_id(task_id)}/release", {}, worker=True
        ))

    @staticmethod
    def _require_object(value: dict[str, Any] | None) -> dict[str, Any]:
        if value is None:
            raise CloudTaskError("Cloud task service returned an empty response.")
        return value

    @staticmethod
    def _invalid() -> Any:
        raise CloudTaskError("Cloud task service returned an invalid worker response.")
