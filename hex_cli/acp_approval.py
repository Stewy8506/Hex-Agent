"""Operator approval bridge for the ACP surface.

The gateway calls ``request_approval`` from inside a running turn; this bridge
notifies the connected editor client and blocks that turn until the client
answers ``session/approvalDecision``. Silence is a denial, never an approval.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from harness_core.capabilities.gateways.reaction_listener import ApprovalDecision, ApprovalRequest
from harness_core.core.approval_lease import ApprovalLeaseManager

_COMMAND_KEYS = ("command", "cmd", "command_line", "script")
_APPROVE_ONCE = {"approve", "allow", "allow_once", "approved", "y", "yes"}
_APPROVE_SCOPE = {"approve_scope", "allow_scope", "allow_project", "a"}
_DENY = {"deny", "reject", "denied", "no", "n"}
_MIN_LEASE_TTL_SECONDS = 60
_MAX_LEASE_TTL_SECONDS = 86400

logger = logging.getLogger(__name__)


class AcpApprovalBridge:
    """Blocking approval bridge between the tool gateway and an ACP client."""

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        session_for_task: Callable[[str | None], str | None],
        workspace_root: Path | str,
        lease_manager: ApprovalLeaseManager | None = None,
        timeout_seconds: float | None = None,
        scope_ttl_seconds: int = 3600,
        client_request: Callable[..., dict[str, Any]] | None = None,
        is_standard: Callable[[], bool] | None = None,
    ) -> None:
        self._emit = emit
        self._session_for_task = session_for_task
        self.workspace_root = str(workspace_root)
        self.lease_manager = lease_manager
        self.scope_ttl_seconds = scope_ttl_seconds
        self._client_request = client_request
        self._is_standard = is_standard or (lambda: False)
        if timeout_seconds is not None:
            self.default_timeout = float(timeout_seconds)
        else:
            try:
                self.default_timeout = float(os.getenv("HEX_APPROVAL_TIMEOUT", "60.0"))
            except ValueError:
                self.default_timeout = 60.0
        self._pending: dict[str, dict[str, Any]] = {}
        # B35: remember recently closed approval ids and why they closed so a late
        # decision can be reported as expired/canceled/resolved rather than a
        # generic "acknowledged" that looks like it might still apply.
        self._closed: dict[str, str] = {}
        self._lock = threading.RLock()

    def _record_closed(self, approval_id: str, reason: str) -> None:
        """Record why an approval left the pending set (bounded, first wins)."""
        self._closed.setdefault(approval_id, reason)
        overflow = len(self._closed) - 512
        if overflow > 0:
            for key in list(self._closed)[:overflow]:
                self._closed.pop(key, None)

    def has_pending(self, approval_id: str) -> bool:
        with self._lock:
            return approval_id in self._pending

    def cancel_pending(
        self,
        task_id: str | None = None,
        session_id: str | None = None,
        reason: str | None = None,
    ) -> int:
        """Withdraw pending approvals bound to a task/session, waking waiters now.

        B48: a canceled turn must not block until the default approval timeout.
        Every matching pending request is resolved as DENY and its waiting thread
        signaled immediately. Silence is still a denial; cancellation just makes
        that denial prompt. Returns the number of waiters woken.
        """
        if task_id is None and session_id is None:
            return 0
        deny_reason = reason or "Canceled by operator; approval withdrawn."
        woken = 0
        with self._lock:
            for approval_id in list(self._pending.keys()):
                entry = self._pending.get(approval_id)
                if entry is None:
                    continue
                request = entry["request"]
                req_task = getattr(request, "task_id", None)
                # Prefer the session captured with the request: after a reload
                # the task→session map may no longer resolve (B41).
                req_session = entry.get("session_id") or self._session_for_task(req_task)
                matches_task = task_id is not None and req_task == task_id
                matches_session = session_id is not None and req_session == session_id
                if not (matches_task or matches_session):
                    continue
                entry["decision"] = ApprovalDecision(
                    decision="DENY",
                    responder_id="operator",
                    platform="acp",
                    timestamp=time.time(),
                    reason=deny_reason,
                )
                entry["event"].set()
                self._pending.pop(approval_id, None)
                self._record_closed(approval_id, "canceled")
                woken += 1
        return woken

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        """Notify the client and block until it decides or the timeout expires."""
        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None and request.timeout_seconds > 0
            else self.default_timeout
        )
        entry: dict[str, Any] = {
            "request": request,
            "event": threading.Event(),
            "decision": None,
            "session_id": self._session_for_task(request.task_id),
        }
        with self._lock:
            self._pending[request.request_id] = entry

        cwd = self._cwd_for(request)
        try:
            if self._client_request is not None and self._is_standard():
                self._request_permission_standard(request, entry, timeout)
            else:
                self._emit({
                    "jsonrpc": "2.0",
                    "method": "session/approvalRequest",
                    "params": {
                        "sessionId": self._session_for_task(request.task_id) or "default",
                        "approvalId": request.request_id,
                        "toolName": request.tool_name,
                        "riskLevel": request.risk_class,
                        "parameters": self.parameters_text(request.arguments),
                        "reason": (
                            f"Privileged {request.tool_name} action ({request.risk_class}); "
                            "review the command before allowing."
                        ),
                        "blastRadius": request.blast_radius,
                        "cwd": cwd,
                    },
                })
            signaled = entry["event"].wait(timeout)
        finally:
            with self._lock:
                self._pending.pop(request.request_id, None)
                self._record_closed(
                    request.request_id,
                    "resolved" if entry["decision"] is not None else "expired",
                )

        decision = entry["decision"]
        if signaled and decision is not None:
            return decision
        return ApprovalDecision(
            decision="DENY",
            platform="acp",
            timestamp=time.time(),
            reason=f"No operator decision within {timeout:.0f}s; denied by default.",
        )

    def _request_permission_standard(
        self,
        request: ApprovalRequest,
        entry: dict[str, Any],
        timeout: float,
    ) -> None:
        """Ask a standard ACP client for permission and feed its answer to resolve()."""
        options = [
            {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "allow_always", "name": "Allow for this session", "kind": "allow_always"},
            {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"},
        ]
        try:
            result = self._client_request(
                "session/request_permission",
                {
                    "sessionId": entry.get("session_id") or self._session_for_task(request.task_id) or "default",
                    "toolCall": {
                        "toolCallId": request.request_id,
                        "title": request.tool_name,
                        "kind": "execute",
                        "status": "pending",
                        "rawInput": request.arguments,
                    },
                    "options": options,
                },
                timeout=timeout,
            )
        except Exception as exc:  # a failed request is a denial, never an approval
            logger.warning("Standard permission request failed (%s); denying by default.", exc)
            self.resolve(request.request_id, "deny", reason=f"Permission request failed: {exc}")
            return

        outcome = result.get("outcome") if isinstance(result, dict) else None
        if isinstance(outcome, dict):
            option_id = str(outcome.get("optionId") or "")
        else:
            option_id = str((result or {}).get("optionId") or "") if isinstance(result, dict) else ""

        if option_id == "allow_always":
            self.resolve(
                request.request_id,
                "approve_scope",
                reason="Client selected allow_always",
                lease_ttl_seconds=self.scope_ttl_seconds,
            )
        elif option_id == "allow_once":
            self.resolve(request.request_id, "approve", reason="Client selected allow_once")
        else:
            self.resolve(request.request_id, "deny", reason=f"Client selected {option_id or 'cancelled'}")

    def resolve(
        self,
        approval_id: str,
        decision: str,
        reason: str | None = None,
        lease_ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Apply a client decision to a waiting turn.

        B27/B30: the outcome is typed (APPROVE/DENY) and reported back to the
        caller; an unrecognized decision is a parameter error, never a silent
        denial. A scoped grant honors a validated ``lease_ttl_seconds``; a
        once-off approval never creates a lease. Silence (timeout) is still a
        denial, handled by ``request_approval``.
        """
        clean = (decision or "").strip().lower()
        if clean in _APPROVE_ONCE:
            outcome, grant_scope = "APPROVE", False
        elif clean in _APPROVE_SCOPE:
            outcome, grant_scope = "APPROVE", True
        elif clean in _DENY:
            outcome, grant_scope = "DENY", False
        else:
            raise ValueError(f"Unknown approval decision: {decision!r}")

        if lease_ttl_seconds is not None:
            self._validate_ttl(lease_ttl_seconds)
        ttl = lease_ttl_seconds if grant_scope else None

        with self._lock:
            entry = self._pending.get(approval_id)
            if entry is None:
                return {
                    "applied": False,
                    "outcome": None,
                    "lease_id": None,
                    "lease_ttl_seconds": None,
                    "closed_reason": self._closed.get(approval_id),
                }
            lease_id = self._grant_scope_lease(entry["request"], ttl) if grant_scope else None
            granted_ttl = ttl if lease_id else None
            entry["decision"] = ApprovalDecision(
                decision=outcome,
                responder_id="operator",
                platform="acp",
                timestamp=time.time(),
                reason=reason or (
                    f"Approved for this project (lease {granted_ttl}s)"
                    if lease_id else f"Operator decision: {outcome}"
                ),
            )
            entry["event"].set()
        return {
            "applied": True,
            "outcome": outcome,
            "lease_id": lease_id,
            "lease_ttl_seconds": granted_ttl,
        }

    def _validate_ttl(self, lease_ttl_seconds: Any) -> int:
        if isinstance(lease_ttl_seconds, bool) or not isinstance(lease_ttl_seconds, int):
            raise ValueError("leaseTtlSeconds must be an integer number of seconds")
        if not (_MIN_LEASE_TTL_SECONDS <= lease_ttl_seconds <= _MAX_LEASE_TTL_SECONDS):
            raise ValueError(
                f"leaseTtlSeconds must be between {_MIN_LEASE_TTL_SECONDS} and {_MAX_LEASE_TTL_SECONDS}"
            )
        return lease_ttl_seconds

    def _grant_scope_lease(self, request: ApprovalRequest, ttl_seconds: int | None = None) -> str | None:
        """Persist a narrowly bound 'allow again' grant for this exact action.

        B45: the grant binds to the full command (exact match) or, for
        no-command tools, to the tool name plus exact argument fingerprint.
        It is scoped to the requesting task/session; a binary basename or
        the workspace cwd never grants broader authority.
        """
        if self.lease_manager is None:
            return None
        ttl = ttl_seconds if ttl_seconds is not None else self.scope_ttl_seconds
        session_id = self._session_for_task(request.task_id)
        command = self.command_text(request.arguments)
        if command:
            lease = self.lease_manager.grant_lease(
                command_prefix=command,
                match_mode="exact",
                tool_name=request.tool_name,
                ttl_seconds=ttl,
                task_id=request.task_id,
                session_id=session_id,
                scope="session",
            )
        else:
            lease = self.lease_manager.grant_lease(
                tool_name=request.tool_name,
                args_fingerprint=self.lease_manager.fingerprint_args(request.arguments),
                ttl_seconds=ttl,
                task_id=request.task_id,
                session_id=session_id,
                scope="session",
            )
        return lease.lease_id

    def _cwd_for(self, request: ApprovalRequest) -> str:
        cwd = request.arguments.get("cwd") if isinstance(request.arguments, dict) else None
        return str(cwd) if isinstance(cwd, str) and cwd.strip() else self.workspace_root

    @staticmethod
    def command_text(arguments: dict[str, Any]) -> str:
        if not isinstance(arguments, dict):
            return ""
        for key in _COMMAND_KEYS:
            val = arguments.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and val:
                return " ".join(str(x) for x in val).strip()
        return ""

    @classmethod
    def parameters_text(cls, arguments: dict[str, Any]) -> str:
        command = cls.command_text(arguments)
        if command:
            return command
        if not arguments:
            return ""
        return json.dumps(arguments, ensure_ascii=False, default=str)