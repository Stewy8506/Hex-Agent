"""Signed, exact-invocation Team approval requests and one-time decisions."""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import re
import threading
import time
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .team_fastlane import redact_activity_text
from .team_mesh import DEVICE_ID_PATTERN, canonical_json_bytes

TEAM_APPROVAL_VERSION = 1
TEAM_APPROVAL_DOMAIN = b"hex/team-approval/v1\0"
_REQUEST_FIELDS = frozenset({
    "version", "request_id", "project_session_id", "host_epoch", "task_id",
    "tool_name", "risk_class", "args_sha256", "summary", "created_at",
    "expires_at", "nonce", "author_device_record_id",
})
_DECISION_FIELDS = frozenset({
    "version", "request_id", "request_digest", "decision",
    "responder_device_record_id", "created_at", "nonce",
})
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class TeamApprovalError(ValueError):
    pass


def _text(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise TeamApprovalError(f"Invalid Team approval {label}.")
    return value


def _timestamp(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise TeamApprovalError(f"Invalid Team approval {label}.")
    return value


def validate_approval_request(value: Any, project_session_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _REQUEST_FIELDS:
        raise TeamApprovalError("Malformed Team approval request.")
    if type(value["version"]) is not int or value["version"] != TEAM_APPROVAL_VERSION:
        raise TeamApprovalError("Unsupported Team approval version.")
    request_id = _text(value["request_id"], "request id", 128)
    if not _ID_RE.fullmatch(request_id):
        raise TeamApprovalError("Invalid Team approval request id.")
    if value["project_session_id"] != project_session_id:
        raise TeamApprovalError("Team approval belongs to a different session.")
    if type(value["host_epoch"]) is not int or value["host_epoch"] < 1:
        raise TeamApprovalError("Invalid Team approval epoch.")
    _text(value["task_id"], "task id", 512)
    _text(value["tool_name"], "tool name", 128)
    if value["risk_class"] not in {"R1", "R2", "R3", "R4"}:
        raise TeamApprovalError("Invalid Team approval risk class.")
    if not isinstance(value["args_sha256"], str) or not _DIGEST_RE.fullmatch(value["args_sha256"]):
        raise TeamApprovalError("Invalid Team approval argument fingerprint.")
    summary = redact_activity_text(_text(value["summary"], "summary", 2048))
    created = _timestamp(value["created_at"], "timestamp")
    expires = _timestamp(value["expires_at"], "expiry")
    if not created + 1 <= expires <= created + 300:
        raise TeamApprovalError("Team approval expiry must be between 1 and 300 seconds.")
    if not isinstance(value["nonce"], str) or not _NONCE_RE.fullmatch(value["nonce"]):
        raise TeamApprovalError("Invalid Team approval nonce.")
    author = value["author_device_record_id"]
    if not isinstance(author, str) or not DEVICE_ID_PATTERN.fullmatch(author):
        raise TeamApprovalError("Invalid Team approval author.")
    return {**dict(value), "summary": summary}


def validate_approval_decision(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _DECISION_FIELDS:
        raise TeamApprovalError("Malformed Team approval decision.")
    if type(value["version"]) is not int or value["version"] != TEAM_APPROVAL_VERSION:
        raise TeamApprovalError("Unsupported Team approval version.")
    request_id = _text(value["request_id"], "request id", 128)
    if not _ID_RE.fullmatch(request_id):
        raise TeamApprovalError("Invalid Team approval request id.")
    if not isinstance(value["request_digest"], str) or not _DIGEST_RE.fullmatch(value["request_digest"]):
        raise TeamApprovalError("Invalid Team approval request digest.")
    if value["decision"] not in {"APPROVE", "DENY"}:
        raise TeamApprovalError("Invalid Team approval decision.")
    responder = value["responder_device_record_id"]
    if not isinstance(responder, str) or not DEVICE_ID_PATTERN.fullmatch(responder):
        raise TeamApprovalError("Invalid Team approval responder.")
    _timestamp(value["created_at"], "timestamp")
    if not isinstance(value["nonce"], str) or not _NONCE_RE.fullmatch(value["nonce"]):
        raise TeamApprovalError("Invalid Team approval decision nonce.")
    return dict(value)


def approval_request_digest(request: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(dict(request))).hexdigest()


def _signing_bytes(value: Mapping[str, Any]) -> bytes:
    return TEAM_APPROVAL_DOMAIN + canonical_json_bytes(dict(value))


def _verify(envelope: Any, value: Mapping[str, Any], public_key: str) -> None:
    if not isinstance(envelope, Mapping) or set(envelope) != {"value", "signature"}:
        raise TeamApprovalError("Malformed signed Team approval.")
    header = envelope["signature"]
    if not isinstance(header, str) or not header.startswith("ed25519:"):
        raise TeamApprovalError("Team approval must use Ed25519.")
    segment = header.split(":", 1)[1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{86}", segment):
        raise TeamApprovalError("Malformed Team approval signature.")
    normalized = public_key.removeprefix("ed25519:")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", normalized):
        raise TeamApprovalError("Invalid enrolled Team approval key.")
    try:
        signature = base64.b64decode(segment + "==", altchars=b"-_", validate=True)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(normalized)).verify(
            signature, _signing_bytes(value)
        )
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise TeamApprovalError("Team approval signature verification failed.") from exc


def sign_approval_request(request: Mapping[str, Any], signer: Any, project_session_id: str) -> dict[str, Any]:
    validated = validate_approval_request(request, project_session_id)
    if validated["author_device_record_id"] != signer.device_id:
        raise TeamApprovalError("Only the author can sign a Team approval request.")
    signature = signer.sign(_signing_bytes(validated))
    return {
        "value": validated,
        "signature": "ed25519:" + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii"),
    }


def verify_approval_request(
    envelope: Any, *, project_session_id: str, public_key: str, now: float | None = None
) -> dict[str, Any]:
    if not isinstance(envelope, Mapping):
        raise TeamApprovalError("Malformed Team approval request envelope.")
    request = validate_approval_request(envelope.get("value"), project_session_id)
    _verify(envelope, request, public_key)
    current = time.time() if now is None else now
    if request["expires_at"] <= current or abs(request["created_at"] - current) > 300:
        raise TeamApprovalError("Team approval request is expired or outside its acceptance window.")
    return request


def sign_approval_decision(decision: Mapping[str, Any], signer: Any) -> dict[str, Any]:
    validated = validate_approval_decision(decision)
    if validated["responder_device_record_id"] != signer.device_id:
        raise TeamApprovalError("Only the responder can sign a Team approval decision.")
    signature = signer.sign(_signing_bytes(validated))
    return {
        "value": validated,
        "signature": "ed25519:" + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii"),
    }


def verify_approval_decision(
    envelope: Any, *, public_key: str, now: float | None = None
) -> dict[str, Any]:
    if not isinstance(envelope, Mapping):
        raise TeamApprovalError("Malformed Team approval decision envelope.")
    decision = validate_approval_decision(envelope.get("value"))
    _verify(envelope, decision, public_key)
    current = time.time() if now is None else now
    if abs(decision["created_at"] - current) > 300:
        raise TeamApprovalError("Team approval decision is outside its acceptance window.")
    return decision


class TeamApprovalBridge:
    """Race the local operator bridge against signed Team peer decisions."""

    def __init__(self, local_bridge: Any, runtime_for_task: Any) -> None:
        self.local_bridge = local_bridge
        self.runtime_for_task = runtime_for_task
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="hex-team-approval"
        )
        self._remote: dict[str, concurrent.futures.Future[Any]] = {}
        self._requests: dict[str, Any] = {}
        self._lock = threading.RLock()

    @property
    def default_timeout(self) -> float:
        return self.local_bridge.default_timeout

    @default_timeout.setter
    def default_timeout(self, value: float) -> None:
        self.local_bridge.default_timeout = value

    def has_pending(self, approval_id: str) -> bool:
        with self._lock:
            remote = approval_id in self._remote and not self._remote[approval_id].done()
        return remote or self.local_bridge.has_pending(approval_id)

    def resolve(self, approval_id: str, decision: str, reason: str | None = None, lease_ttl_seconds: int | None = None) -> Any:
        return self.local_bridge.resolve(approval_id, decision, reason, lease_ttl_seconds)

    def cancel_pending(self, task_id: str | None = None, session_id: str | None = None, reason: str | None = None) -> int:
        woken = self.local_bridge.cancel_pending(task_id, session_id, reason)
        with self._lock:
            remote = list(self._remote.items())
        for approval_id, future in remote:
            request = self._requests.get(approval_id)
            req_task = getattr(request, "task_id", None)
            req_session = getattr(request, "session_id", None)
            if req_session is None:
                resolver = getattr(self.local_bridge, "_session_for_task", None)
                req_session = resolver(req_task) if resolver is not None else None
            if not (
                (task_id is not None and req_task == task_id)
                or (session_id is not None and req_session == session_id)
            ):
                continue
            future.cancel()
            runtime = self.runtime_for_task(req_task)
            loop = getattr(runtime, "_loop", None) if runtime is not None else None
            if loop is not None:
                asyncio_run_coroutine_threadsafe(
                    runtime.cancel_approval(approval_id, reason or "Approval canceled."),
                    loop,
                )
        return woken

    def request_approval(self, request: Any) -> Any:
        from harness_core.capabilities.gateways.reaction_listener import ApprovalDecision

        runtime = self.runtime_for_task(request.task_id)
        loop = getattr(runtime, "_loop", None) if runtime is not None else None
        if runtime is None or loop is None or not runtime.status().get("running"):
            return self.local_bridge.request_approval(request)
        timeout = request.timeout_seconds or runtime.approval_timeout
        fingerprint = request.args_fingerprint
        if not isinstance(fingerprint, str) or not _DIGEST_RE.fullmatch(fingerprint):
            fingerprint = hashlib.sha256(canonical_json_bytes(request.arguments)).hexdigest()
        remote = asyncio_run_coroutine_threadsafe(
            runtime.request_approval(
                approval_id=request.request_id,
                task_id=request.task_id or "",
                tool_name=request.tool_name,
                risk_class=request.risk_class,
                args_sha256=fingerprint,
                summary=request.blast_radius or f"Team approval for {request.tool_name}",
                timeout=timeout,
            ),
            loop,
        )
        local = self._executor.submit(self.local_bridge.request_approval, request)
        with self._lock:
            self._remote[request.request_id] = remote
            self._requests[request.request_id] = request
        deadline = time.monotonic() + float(timeout)
        waiting = {remote, local}
        try:
            while waiting:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done, _ = concurrent.futures.wait(
                    waiting, timeout=remaining,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                if local in done:
                    remote.cancel()
                    return local.result()
                if remote in done:
                    waiting.discard(remote)
                    try:
                        result = remote.result()
                    except Exception:
                        continue
                    if result.get("status") == "decided":
                        self.local_bridge.resolve(
                            request.request_id, "DENY",
                            "A signed Team peer decided this approval.",
                        )
                        return ApprovalDecision(
                            decision=result["decision"],
                            responder_id=result.get("responder_id"),
                            platform="team",
                            reason="Signed Team peer decision.",
                        )
                    if result.get("status") in {"unavailable", "closed"}:
                        continue
            remote.cancel()
            self.local_bridge.resolve(
                request.request_id, "DENY", "Team approval timed out; denied by default."
            )
            return ApprovalDecision(
                decision="DENY", platform="team",
                reason="No operator or signed Team decision arrived before timeout.",
            )
        finally:
            with self._lock:
                if self._remote.get(request.request_id) is remote:
                    self._remote.pop(request.request_id, None)
                    self._requests.pop(request.request_id, None)


def asyncio_run_coroutine_threadsafe(coroutine: Any, loop: Any) -> concurrent.futures.Future[Any]:
    import asyncio

    return asyncio.run_coroutine_threadsafe(coroutine, loop)
