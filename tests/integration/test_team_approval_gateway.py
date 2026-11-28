"""Gateway integration for signed, one-invocation Team approval decisions."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from cloud.team_approval import TeamApprovalBridge
from harness_core.client.acp_approval import AcpApprovalBridge
from harness_core.core.models import RiskClass, TaskSubmitRequest
from harness_core.gateway import PolicyBlockedError, PolicyDecisionType, ToolGateway, ToolSpec
from harness_core.storage.db import LedgerStore, canonical_json, sha256_hex
from harness_core.tool_policy import ToolPolicy


class Capture:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.event = threading.Event()

    def __call__(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        self.event.set()

    def wait_for_request(self, timeout: float = 3.0) -> dict[str, Any]:
        assert self.event.wait(timeout), "local approval request was not emitted"
        return next(message["params"] for message in self.messages if message["method"] == "session/approvalRequest")


class RuntimeThread:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self.ready.wait(3.0)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.ready.set()
        self.loop.run_forever()

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=3.0)
        self.loop.close()


class TeamRuntimeStub:
    def __init__(self, loop: asyncio.AbstractEventLoop, result: dict[str, Any], timeout: float = 1.0) -> None:
        self._loop = loop
        self.result = result
        self.approval_timeout = timeout
        self.calls: list[dict[str, Any]] = []
        self.called = threading.Event()
        self.release = asyncio.Event()

    def status(self) -> dict[str, Any]:
        return {"running": True}

    async def request_approval(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        self.called.set()
        await self.release.wait()
        return dict(self.result)

    def finish(self) -> None:
        self._loop.call_soon_threadsafe(self.release.set)


def make_gateway(tmp_path: Path, executions: list[dict[str, Any]]) -> tuple[LedgerStore, ToolGateway, str]:
    ledger = LedgerStore(tmp_path / "ledger.db")
    gateway = ToolGateway(ledger)
    gateway.register_tool(
        ToolSpec(
            tool_id="deploy",
            description="Privileged deployment used to exercise Team approval gating",
            risk_class=RiskClass.R3,
            handler=lambda ws, args: executions.append(args) or {"ok": True, "target": args.get("target", "")},
        )
    )
    task_id = ledger.submit_task(
        TaskSubmitRequest(goal="Deploy the build", workspace_root=str(tmp_path))
    )["task_id"]
    return ledger, gateway, task_id


def invoke(
    gateway: ToolGateway,
    task_id: str,
    args: dict[str, Any],
    workspace_dir: Path,
    outcome: dict[str, Any],
) -> threading.Thread:
    def run() -> None:
        try:
            outcome["result"] = gateway.invoke(
                task_id=task_id,
                attempt_id="att-1",
                step_id="step-1",
                sequence_in_step=0,
                tool_id="deploy",
                args=args,
                workspace_dir=workspace_dir,
            )
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_remote_approval_executes_once_with_the_original_argument_fingerprint(tmp_path: Path) -> None:
    executions: list[dict[str, Any]] = []
    ledger, gateway, task_id = make_gateway(tmp_path, executions)
    runtime_thread = RuntimeThread()
    runtime = TeamRuntimeStub(
        runtime_thread.loop,
        {"status": "decided", "decision": "APPROVE", "responder_id": "dev_b"},
    )
    capture = Capture()
    local = AcpApprovalBridge(capture, lambda _task_id: "sess_1", tmp_path, timeout_seconds=5.0)
    bridge = TeamApprovalBridge(local, lambda _task_id: runtime)
    gateway.approval_bridge = bridge
    args = {"target": "staging", "api_key": "sk-" + "a" * 24}
    outcome: dict[str, Any] = {}
    try:
        thread = invoke(gateway, task_id, args, tmp_path, outcome)
        assert runtime.called.wait(3.0)
        assert thread.is_alive()
        request = runtime.calls[0]
        assert request["args_sha256"] == sha256_hex(canonical_json(args))
        assert args["api_key"] not in str(request)
        runtime.finish()
        thread.join(timeout=3.0)

        assert not thread.is_alive()
        assert outcome.get("error") is None, outcome.get("error")
        assert outcome["result"]["target"] == "staging"
        assert executions == [args]
        assert not local.has_pending(request["approval_id"])
        approvals = ledger.list_approvals(task_id=task_id, decision="APPROVED")
        assert len(approvals) == 1
        assert approvals[0]["decided_by"] == "team:dev_b"

        same_args = {**args, "api_key": "sk-" + "b" * 24}
        decision, _ = gateway.evaluate_policy(ledger.get_task(task_id), gateway.tools["deploy"], same_args)
        assert decision == PolicyDecisionType.REQUIRE_APPROVAL
    finally:
        runtime.finish()
        bridge._executor.shutdown(wait=True)
        runtime_thread.close()
        ledger.close()


def test_remote_deny_has_no_tool_side_effect(tmp_path: Path) -> None:
    executions: list[dict[str, Any]] = []
    ledger, gateway, task_id = make_gateway(tmp_path, executions)
    runtime_thread = RuntimeThread()
    runtime = TeamRuntimeStub(
        runtime_thread.loop,
        {"status": "decided", "decision": "DENY", "responder_id": "dev_b"},
    )
    local = AcpApprovalBridge(Capture(), lambda _task_id: "sess_1", tmp_path, timeout_seconds=5.0)
    bridge = TeamApprovalBridge(local, lambda _task_id: runtime)
    gateway.approval_bridge = bridge
    outcome: dict[str, Any] = {}
    try:
        thread = invoke(gateway, task_id, {"target": "production"}, tmp_path, outcome)
        assert runtime.called.wait(3.0)
        runtime.finish()
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert isinstance(outcome.get("error"), PolicyBlockedError)
        assert executions == []
        assert len(ledger.list_approvals(task_id=task_id, decision="REJECTED")) == 1
        assert not local.has_pending(runtime.calls[0]["approval_id"])
    finally:
        runtime.finish()
        bridge._executor.shutdown(wait=True)
        runtime_thread.close()
        ledger.close()


def test_remote_timeout_denies_without_execution(tmp_path: Path) -> None:
    executions: list[dict[str, Any]] = []
    ledger, gateway, task_id = make_gateway(tmp_path, executions)
    runtime_thread = RuntimeThread()
    runtime = TeamRuntimeStub(
        runtime_thread.loop,
        {"status": "timed_out", "decision": "DENY"},
        timeout=0.05,
    )
    local = AcpApprovalBridge(Capture(), lambda _task_id: "sess_1", tmp_path, timeout_seconds=5.0)
    bridge = TeamApprovalBridge(local, lambda _task_id: runtime)
    gateway.approval_bridge = bridge
    outcome: dict[str, Any] = {}
    try:
        thread = invoke(gateway, task_id, {"target": "staging"}, tmp_path, outcome)
        assert runtime.called.wait(3.0)
        runtime.finish()
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert isinstance(outcome.get("error"), PolicyBlockedError)
        assert executions == []
        assert len(ledger.list_approvals(task_id=task_id, decision="REJECTED")) == 1
        assert not local.has_pending(runtime.calls[0]["approval_id"])
    finally:
        runtime.finish()
        bridge._executor.shutdown(wait=True)
        runtime_thread.close()
        ledger.close()


def test_local_policy_deny_cannot_be_overridden_by_team_approval(tmp_path: Path) -> None:
    executions: list[dict[str, Any]] = []
    ledger, gateway, task_id = make_gateway(tmp_path, executions)
    runtime_thread = RuntimeThread()
    runtime = TeamRuntimeStub(runtime_thread.loop, {"status": "decided", "decision": "APPROVE"})
    gateway.tool_policy = ToolPolicy({"deploy": "deny"})
    bridge = TeamApprovalBridge(
        AcpApprovalBridge(Capture(), lambda _task_id: "sess_1", tmp_path),
        lambda _task_id: runtime,
    )
    gateway.approval_bridge = bridge
    try:
        with pytest.raises(PolicyBlockedError, match="denied by tool policy"):
            gateway.invoke(
                task_id=task_id,
                attempt_id="att-1",
                step_id="step-1",
                sequence_in_step=0,
                tool_id="deploy",
                args={"target": "staging"},
                workspace_dir=tmp_path,
            )
        assert runtime.calls == []
        assert executions == []
        assert ledger.list_approvals(task_id=task_id) == []
    finally:
        bridge._executor.shutdown(wait=True)
        runtime_thread.close()
        ledger.close()


def test_non_team_task_keeps_the_local_operator_bridge(tmp_path: Path) -> None:
    executions: list[dict[str, Any]] = []
    ledger, gateway, task_id = make_gateway(tmp_path, executions)
    capture = Capture()
    local = AcpApprovalBridge(capture, lambda _task_id: "sess_1", tmp_path, timeout_seconds=5.0)
    bridge = TeamApprovalBridge(local, lambda _task_id: None)
    gateway.approval_bridge = bridge
    outcome: dict[str, Any] = {}
    try:
        thread = invoke(gateway, task_id, {"target": "staging"}, tmp_path, outcome)
        params = capture.wait_for_request()
        assert thread.is_alive()
        assert local.resolve(params["approvalId"], "approve")["applied"] is True
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert outcome.get("error") is None, outcome.get("error")
        assert executions == [{"target": "staging"}]
        approvals = ledger.list_approvals(task_id=task_id, decision="APPROVED")
        assert approvals[0]["decided_by"].startswith("acp:")
        assert not bridge.has_pending(params["approvalId"])
    finally:
        bridge._executor.shutdown(wait=True)
        ledger.close()
