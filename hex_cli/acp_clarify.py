"""Interactive clarification bridge for the ACP surface.

When the model calls ``clarify`` inside an ACP session, this bridge emits
``session/clarifyRequest`` and blocks that turn thread until the client sends
``session/clarifyResponse`` (or until the turn is canceled / session reloads).
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from typing import Any


class AcpClarifyBridge:
    """Blocking clarification request/response bridge between ToolGateway and ACP clients."""

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        session_for_task: Callable[[str | None], str | None],
        timeout_seconds: float | None = None,
    ) -> None:
        self._emit = emit
        self._session_for_task = session_for_task
        if timeout_seconds is not None:
            self.default_timeout = float(timeout_seconds)
        else:
            try:
                self.default_timeout = float(os.getenv("HEX_CLARIFY_TIMEOUT", "300.0"))
            except ValueError:
                self.default_timeout = 300.0
        self._pending: dict[str, dict[str, Any]] = {}
        self._closed: dict[str, str] = {}
        self._lock = threading.RLock()

    def _record_closed(self, clarify_id: str, reason: str) -> None:
        self._closed.setdefault(clarify_id, reason)
        overflow = len(self._closed) - 512
        if overflow > 0:
            for key in list(self._closed)[:overflow]:
                self._closed.pop(key, None)

    def has_pending(self, clarify_id: str) -> bool:
        with self._lock:
            return clarify_id in self._pending

    def cancel_pending(
        self,
        task_id: str | None = None,
        session_id: str | None = None,
        reason: str | None = None,
    ) -> int:
        """Wake waiting clarification calls bound to a canceled or reloaded turn."""
        if task_id is None and session_id is None:
            return 0
        cancel_reason = reason or "Canceled by operator; clarification withdrawn."
        woken = 0
        with self._lock:
            for cid in list(self._pending.keys()):
                entry = self._pending.get(cid)
                if entry is None:
                    continue
                req_task = entry.get("task_id")
                req_session = entry.get("session_id") or self._session_for_task(req_task)
                matches_task = task_id is not None and req_task == task_id
                matches_session = session_id is not None and req_session == session_id
                if not (matches_task or matches_session):
                    continue
                entry["response"] = {
                    "ok": False,
                    "clarify_id": cid,
                    "question": entry["question"],
                    "options": entry["options"],
                    "context": entry["context"],
                    "clarification_needed": False,
                    "skipped": True,
                    "answer": "",
                    "error": cancel_reason,
                }
                entry["event"].set()
                self._pending.pop(cid, None)
                self._record_closed(cid, "canceled")
                woken += 1
        return woken

    def request_clarification(
        self,
        *,
        task_id: str | None,
        question: str,
        options: list[str] | None = None,
        context: str = "",
        allow_freeform: bool = True,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Emit ``session/clarifyRequest`` and block until resolved, skipped, or timed out."""
        clarify_id = f"clr_{uuid.uuid4().hex[:12]}"
        clean_options = [str(o) for o in (options or []) if str(o).strip()]
        session_id = self._session_for_task(task_id) or "default"
        timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None and timeout_seconds > 0
            else self.default_timeout
        )
        entry: dict[str, Any] = {
            "task_id": task_id,
            "session_id": session_id,
            "question": question,
            "options": clean_options,
            "context": context,
            "allow_freeform": bool(allow_freeform),
            "event": threading.Event(),
            "response": None,
        }
        with self._lock:
            self._pending[clarify_id] = entry

        try:
            self._emit({
                "jsonrpc": "2.0",
                "method": "session/clarifyRequest",
                "params": {
                    "sessionId": session_id,
                    "clarifyId": clarify_id,
                    "question": question,
                    "options": clean_options,
                    "context": context,
                    "allowFreeform": bool(allow_freeform),
                },
            })
            signaled = entry["event"].wait(timeout)
        finally:
            with self._lock:
                self._pending.pop(clarify_id, None)
                self._record_closed(
                    clarify_id,
                    "resolved" if entry["response"] is not None else "expired",
                )

        response = entry["response"]
        if signaled and isinstance(response, dict):
            return response
        return {
            "ok": False,
            "clarify_id": clarify_id,
            "question": question,
            "options": clean_options,
            "context": context,
            "clarification_needed": False,
            "skipped": True,
            "answer": "",
            "error": f"No clarification answer received within {timeout:.0f}s.",
        }

    def resolve(
        self,
        clarify_id: str,
        *,
        session_id: str | None = None,
        answer: str = "",
        selected_option: str | None = None,
        skipped: bool = False,
    ) -> dict[str, Any]:
        """Deliver an operator response to a waiting clarification request."""
        answer = str(answer or "").strip()
        selected_option = (
            str(selected_option).strip() if selected_option is not None else None
        )
        if len(answer) > 4000:
            return {"applied": False, "closed_reason": None, "error": "Answer is too long"}
        with self._lock:
            entry = self._pending.get(clarify_id)
            if entry is None:
                return {
                    "applied": False,
                    "closed_reason": self._closed.get(clarify_id),
                }
            if session_id is not None and entry.get("session_id") != session_id:
                return {"applied": False, "closed_reason": None, "error": "Session mismatch"}
            final_answer = answer or selected_option or ""
            if answer and selected_option and answer != selected_option:
                return {"applied": False, "closed_reason": None, "error": "Conflicting clarification answers"}
            if not skipped and not final_answer:
                return {"applied": False, "closed_reason": None, "error": "Provide an answer or skip"}
            if not skipped and not entry.get("allow_freeform", True):
                if final_answer not in entry.get("options", []):
                    return {"applied": False, "closed_reason": None, "error": "Select a listed option"}
            entry["response"] = {
                "ok": True,
                "clarify_id": clarify_id,
                "question": entry["question"],
                "options": entry["options"],
                "context": entry["context"],
                "clarification_needed": False,
                "answer": "" if skipped else final_answer,
                "selected_option": selected_option,
                "skipped": bool(skipped),
            }
            entry["event"].set()
            self._pending.pop(clarify_id, None)
            self._record_closed(clarify_id, "resolved")
            return {"applied": True, "closed_reason": None}
