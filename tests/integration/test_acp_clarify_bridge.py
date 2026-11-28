"""Blocking ACP clarification, ownership, cancellation, and timeout regressions."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from harness_core.client.acp import ACPServer, ACPSession
from harness_core.client.acp_clarify import AcpClarifyBridge
from harness_core.core.models import TaskSubmitRequest
from harness_core.gateway import ToolGateway
from harness_core.storage.db import LedgerStore


class ClarifyCapture:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.event = threading.Event()

    def __call__(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        self.event.set()

    def request(self, timeout: float = 5.0) -> dict[str, Any]:
        assert self.event.wait(timeout), "clarification request was not emitted"
        for message in self.messages:
            if message.get("method") == "session/clarifyRequest":
                return message["params"]
        raise AssertionError("no clarification request was emitted")


def make_server(tmp_path: Path):
    ledger = LedgerStore(tmp_path / "ledger.db")
    gateway = ToolGateway(ledger)
    task_id = ledger.submit_task(
        TaskSubmitRequest(goal="Clarify the design", workspace_root=str(tmp_path))
    )["task_id"]
    capture = ClarifyCapture()
    server = ACPServer(
        orchestrator=SimpleNamespace(gateway=gateway, ledger=ledger),
        workspace_root=tmp_path,
    )
    server._emit = capture
    session = ACPSession(
        session_id="sess_owner",
        workspace_root=tmp_path,
        last_task_id=task_id,
    )
    other = ACPSession(session_id="sess_other", workspace_root=tmp_path)
    server.sessions = {session.session_id: session, other.session_id: other}
    _ = server.orchestrator
    return ledger, gateway, server, capture, session, other, task_id


def invoke_clarify(gateway: ToolGateway, task_id: str, workspace: Path, outcome: dict[str, Any]) -> threading.Thread:
    def run() -> None:
        try:
            outcome["result"] = gateway.invoke(
                task_id=task_id,
                attempt_id="att_clarify",
                step_id="step_clarify",
                sequence_in_step=0,
                tool_id="clarify",
                args={
                    "question": "Which bridge should we use?",
                    "options": ["WebSocket", "stdio"],
                    "context": "Desktop transport",
                },
                workspace_dir=workspace,
            )
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_gateway_clarify_blocks_and_acp_enforces_session_ownership(tmp_path: Path) -> None:
    ledger, gateway, server, capture, _, other, task_id = make_server(tmp_path)
    try:
        outcome: dict[str, Any] = {}
        thread = invoke_clarify(gateway, task_id, tmp_path, outcome)
        request = capture.request()
        assert request["sessionId"] == "sess_owner"
        assert thread.is_alive()

        rejected = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/clarifyResponse",
            "params": {
                "sessionId": other.session_id,
                "clarifyId": request["clarifyId"],
                "answer": "WebSocket",
            },
        })
        assert "error" in rejected
        assert thread.is_alive()

        accepted = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/clarifyResponse",
            "params": {
                "sessionId": "sess_owner",
                "clarifyId": request["clarifyId"],
                "answer": "WebSocket",
                "selectedOption": "WebSocket",
            },
        })["result"]
        assert accepted == {"clarifyId": request["clarifyId"], "status": "applied", "applied": True}
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert outcome["result"]["answer"] == "WebSocket"
        assert outcome["result"]["clarification_needed"] is False
    finally:
        ledger.close()


def test_session_cancel_wakes_pending_clarification(tmp_path: Path) -> None:
    ledger, gateway, server, capture, session, _, task_id = make_server(tmp_path)
    try:
        session.running = True
        outcome: dict[str, Any] = {}
        thread = invoke_clarify(gateway, task_id, tmp_path, outcome)
        capture.request()
        result = server._handle_session_cancel({"sessionId": session.session_id})
        assert result["cancelled"] is True
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert outcome["result"]["skipped"] is True
        assert "Canceled" in outcome["result"]["error"]
    finally:
        ledger.close()


def test_followup_prompt_wakes_pending_clarification(tmp_path: Path) -> None:
    ledger, gateway, server, capture, session, _, task_id = make_server(tmp_path)
    try:
        session.running = True
        outcome: dict[str, Any] = {}
        thread = invoke_clarify(gateway, task_id, tmp_path, outcome)
        capture.request()
        rejected = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/prompt",
            "params": {
                "sessionId": session.session_id,
                "prompt": "Use a different approach",
            },
        })
        assert "error" in rejected
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert outcome["result"]["skipped"] is True
        assert "Superseded" in outcome["result"]["error"]
    finally:
        ledger.close()


def test_clarify_timeout_and_option_validation(tmp_path: Path) -> None:
    capture = ClarifyCapture()
    bridge = AcpClarifyBridge(capture, lambda task_id: "sess_owner", timeout_seconds=0.02)
    timed_out = bridge.request_clarification(task_id="task_1", question="Continue?")
    assert timed_out["skipped"] is True
    assert "No clarification answer" in timed_out["error"]

    capture = ClarifyCapture()
    bridge = AcpClarifyBridge(capture, lambda task_id: "sess_owner", timeout_seconds=5.0)
    outcome: dict[str, Any] = {}

    def request() -> None:
        outcome["result"] = bridge.request_clarification(
            task_id="task_2",
            question="Pick one",
            options=["A", "B"],
            allow_freeform=False,
        )

    thread = threading.Thread(target=request, daemon=True)
    thread.start()
    params = capture.request()
    invalid = bridge.resolve(
        params["clarifyId"],
        session_id="sess_owner",
        answer="not listed",
    )
    assert invalid["applied"] is False
    assert thread.is_alive()
    blank = bridge.resolve(params["clarifyId"], session_id="sess_owner")
    assert blank["applied"] is False
    conflict = bridge.resolve(
        params["clarifyId"],
        session_id="sess_owner",
        answer="A",
        selected_option="B",
    )
    assert conflict["applied"] is False
    assert thread.is_alive()
    valid = bridge.resolve(
        params["clarifyId"],
        session_id="sess_owner",
        selected_option="B",
    )
    assert valid["applied"] is True
    thread.join(timeout=5.0)
    assert outcome["result"]["answer"] == "B"
