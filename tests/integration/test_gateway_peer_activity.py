"""Gateway integration for JIT peer-activity injection and the bounded ask_peer tool."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from harness_core.core.models import RiskClass, TaskSubmitRequest
from harness_core.gateway import ToolGateway
from harness_core.storage.db import LedgerStore


def make_gateway(tmp_path: Path) -> tuple[LedgerStore, ToolGateway, str]:
    ledger = LedgerStore(tmp_path / "ledger.db")
    gateway = ToolGateway(ledger)
    task_id = ledger.submit_task(
        TaskSubmitRequest(goal="Team-aware tool execution", workspace_root=str(tmp_path))
    )["task_id"]
    return ledger, gateway, task_id


class _StubAdvisor:
    tools = {"read_file", "search_files", "list_files", "write_file", "patch"}

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, dict[str, Any], Path]] = []

    def advise(self, tool_id: str, args: dict[str, Any], *, workspace_dir: Path) -> dict[str, Any] | None:
        if self.fail:
            raise RuntimeError("advisor exploded")
        self.calls.append((tool_id, args, workspace_dir))
        if str(args.get("path") or "").startswith("src/parser.py"):
            return {
                "relevance": "direct-overlap",
                "peers": [{
                    "peer": "dev_peer",
                    "relevance": "direct-overlap",
                    "state": "RUNNING",
                    "claims": ["src/parser.py"],
                    "contract_changes": [],
                    "expires_at": 999,
                }],
                "guidance": "Avoid editing 'src/parser.py' while the peer claim is active.",
            }
        return None


def _invoke_read(
    gateway: ToolGateway, task_id: str, workspace: Path, path: str, sequence: int = 0
) -> dict[str, Any]:
    return gateway.invoke(
        task_id=task_id,
        attempt_id="att-1",
        step_id="step-1",
        sequence_in_step=sequence,
        tool_id="read_file",
        args={"path": path},
        workspace_dir=workspace,
    )


def test_peer_activity_block_is_appended_only_on_overlap(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "parser.py").write_text("value = 1\n", encoding="utf-8")
    (workspace / "src" / "ui.py").write_text("value = 2\n", encoding="utf-8")
    _ledger, gateway, task_id = make_gateway(tmp_path)
    advisor = _StubAdvisor()
    gateway.peer_activity_advisor = advisor

    overlap = _invoke_read(gateway, task_id, workspace, "src/parser.py")
    assert overlap["ok"] is True
    assert overlap["peer_activity"]["relevance"] == "direct-overlap"
    assert overlap["peer_activity"]["peers"][0]["peer"] == "dev_peer"
    assert advisor.calls[0][0] == "read_file"
    assert advisor.calls[0][2] == workspace

    quiet = _invoke_read(gateway, task_id, workspace, "src/ui.py", sequence=1)
    assert quiet["ok"] is True
    assert "peer_activity" not in quiet

    gateway.peer_activity_advisor = _StubAdvisor(fail=True)
    _ledger2, gateway2, task_id2 = make_gateway(tmp_path / "second")
    degraded = gateway2.invoke(
        task_id=task_id2, attempt_id="att-1", step_id="step-1", sequence_in_step=0,
        tool_id="read_file", args={"path": "src/parser.py"}, workspace_dir=workspace,
    )
    assert degraded["ok"] is True
    assert "peer_activity" not in degraded


def test_ask_peer_is_bounded_and_requires_a_running_team(tmp_path: Path) -> None:
    _ledger, gateway, task_id = make_gateway(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    unavailable = gateway.invoke(
        task_id=task_id, attempt_id="att-1", step_id="step-1", sequence_in_step=0,
        tool_id="ask_peer",
        args={"peer_device_id": "dev_peer", "task_id": "task_1", "question": "hi"},
        workspace_dir=workspace,
    )
    assert unavailable["ok"] is False
    assert "No team session" in unavailable["error"]

    calls: list[tuple[str, str, str]] = []

    def provider(peer_device_id: str, question: str, task: str) -> dict[str, Any]:
        calls.append((peer_device_id, question, task))
        return {"answer": "src/parser.py owns the parser scope", "from": "dev_peer"}

    gateway.team_ask_peer_provider = provider
    answered = gateway.invoke(
        task_id=task_id, attempt_id="att-1", step_id="step-1", sequence_in_step=0,
        tool_id="ask_peer",
        args={"peer_device_id": "dev_peer", "task_id": "task_1", "question": "Who owns the parser?"},
        workspace_dir=workspace,
    )
    assert answered["ok"] is True
    assert answered["answer"] == "src/parser.py owns the parser scope"
    assert calls == [("dev_peer", "Who owns the parser?", "task_1")]

    for bad_args in (
        {"peer_device_id": "dev_peer", "task_id": "task_1"},
        {"peer_device_id": "", "task_id": "task_1", "question": "hi"},
        {"peer_device_id": "dev_peer", "task_id": "", "question": "hi"},
        {"peer_device_id": "dev_peer", "task_id": "task_1", "question": "x" * 513},
    ):
        result = gateway.invoke(
            task_id=task_id, attempt_id="att-1", step_id="step-1", sequence_in_step=0,
            tool_id="ask_peer", args=bad_args, workspace_dir=workspace,
        )
        assert result["ok"] is False
        assert result["status"] == "error"

    def exploding_provider(*_args: Any) -> dict[str, Any]:
        raise RuntimeError("peer link failed with api_key=sk-abcdef1234567890")

    gateway.team_ask_peer_provider = exploding_provider
    failed = gateway.invoke(
        task_id=task_id, attempt_id="att-1", step_id="step-1", sequence_in_step=0,
        tool_id="ask_peer",
        args={"peer_device_id": "dev_peer", "task_id": "task_1", "question": "hi"},
        workspace_dir=workspace,
    )
    assert failed["ok"] is False
    assert "sk-abcdef1234567890" not in failed["error"]


def test_ask_peer_is_listed_as_a_builtin_tool() -> None:
    definitions = {item["id"]: item for item in ToolGateway.list_tool_definitions()}
    assert definitions["ask_peer"]["name"] == "ask_peer"
    assert set(definitions["ask_peer"]["parameters"]["required"]) == {
        "peer_device_id", "task_id", "question",
    }
