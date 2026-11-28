"""Plan-mode policy, artifact, prompt, and model-tool visibility regressions."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from harness_core.cognition.plan_prompt import PLAN_WORKFLOW_INSTRUCTIONS, build_plan_turn_directive
from harness_core.core.models import PLAN_MODE_ALLOWED_TOOLS, TaskSubmitRequest
from harness_core.core.orchestrator import HarnessOrchestrator
from harness_core.core.react_loop import ReActConfig, ReActLoop
from harness_core.gateway import PolicyBlockedError, PolicyDecisionType, ToolGateway
from harness_core.storage.db import LedgerStore


@pytest.fixture
def planning_env(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ledger = LedgerStore(tmp_path / "ledger.db")
    gateway = ToolGateway(ledger)
    task = ledger.submit_task(
        TaskSubmitRequest(
            goal="Design the bridge",
            workspace_root=str(workspace),
            execution_mode="react_loop",
            mode="ask",
        )
    )
    yield workspace, ledger, gateway, task
    ledger.close()


def test_plan_mode_is_normalized_and_durable(planning_env) -> None:
    _, ledger, _, task = planning_env
    stored = ledger.get_task(task["task_id"])
    assert stored["mode"] == "plan"
    assert stored["constraints"]["mode"] == "plan"
    assert set(stored["constraints"]["allowed_tools"]) == PLAN_MODE_ALLOWED_TOOLS


def test_gateway_denies_mutations_and_restricts_plan_subtools(planning_env) -> None:
    _, _, gateway, task = planning_env
    stored = gateway.ledger.get_task(task["task_id"])
    cases = [
        ("write_file", {"path": "app.py", "content": "mutated"}),
        ("terminal", {"command": "touch mutated"}),
        ("memory", {"action": "add", "content": "mutated"}),
        ("delegate", {"goal": "Implement it", "role": "coder"}),
    ]
    for tool_id, args in cases:
        decision, reason = gateway.evaluate_policy(stored, gateway.tools[tool_id], args)
        assert decision == PolicyDecisionType.DENY
        assert reason

    for tool_id, args in [
        ("read_file", {"path": "app.py"}),
        ("todo", {"action": "add", "content": "Inspect bridge"}),
        ("write_plan", {"markdown": "# Bridge plan"}),
        ("clarify", {"question": "Which bridge?"}),
        ("memory", {"action": "read"}),
        ("delegate", {"goal": "Research bridges", "role": "researcher"}),
    ]:
        decision, reason = gateway.evaluate_policy(stored, gateway.tools[tool_id], args)
        assert decision == PolicyDecisionType.ALLOW, (tool_id, reason)


def test_plan_writer_persists_scoped_markdown_and_rejects_escapes(planning_env) -> None:
    workspace, _, gateway, _ = planning_env
    writer = gateway.tools["write_plan"].handler
    result = writer(workspace, {"title": "Bridge", "markdown": "# Bridge\n\nRead first."})
    plan = result["plan"]
    assert re.fullmatch(
        r"\.hex/plans/\d{4}-\d{2}-\d{2}_\d{6}-bridge\.md",
        plan["path"],
    )
    assert (workspace / plan["path"]).read_text(encoding="utf-8") == plan["markdown"]
    assert not list((workspace / ".hex" / "plans").glob("*.tmp"))

    for bad_path in [
        "/tmp/escape.md",
        ".hex/plans/../escape.md",
        ".hermes/plans/escape.md",
        ".hex/plans/escape.txt",
        ".hex/plans/nested\\escape.md",
    ]:
        rejected = writer(workspace, {"path": bad_path, "markdown": "# Escape"})
        assert rejected["ok"] is False

    outside = workspace.parent / "outside"
    outside.mkdir()
    (workspace / ".hex" / "plans").rename(outside / "plans")
    (workspace / ".hex" / "plans").symlink_to(outside / "plans", target_is_directory=True)
    with pytest.raises(PolicyBlockedError):
        writer(workspace, {"path": ".hex/plans/escape.md", "markdown": "# Escape"})
    assert not (outside / "plans" / "escape.md").exists()


def test_todo_supports_cancelled_status_and_parent(planning_env) -> None:
    workspace, _, gateway, _ = planning_env
    todo = gateway.tools["todo"].handler
    result = todo(
        workspace,
        {
            "action": "add",
            "items": [
                {"id": "parent", "content": "Design"},
                {"id": "child", "task": "Review", "parent": "parent", "status": "cancelled"},
            ],
        },
    )
    assert result["ok"] is True
    child = result["todos"][1]
    assert child["content"] == "Review"
    assert child["parent"] == "parent"
    assert child["status"] == "cancelled"
    persisted = json.loads((workspace / ".hex" / "todo.json").read_text(encoding="utf-8"))
    assert persisted[1]["parent"] == "parent"


def test_react_filters_model_tools_and_persists_plan_constraints(planning_env) -> None:
    workspace, ledger, gateway, _ = planning_env
    config = ReActConfig(
        mode="plan",
        tool_definitions=[
            {"name": "read_file"},
            {"name": "write_plan"},
            {"name": "write_file"},
        ],
    )
    loop = ReActLoop(gateway=gateway, workspace_root=workspace, ledger=ledger, config=config)
    assert [item["name"] for item in loop._active_tool_definitions()] == ["read_file", "write_plan"]
    task_id = loop._resolve_gateway_task_id(workspace)
    stored = ledger.get_task(task_id)
    assert stored["mode"] == "plan"
    assert set(stored["constraints"]["allowed_tools"]) == PLAN_MODE_ALLOWED_TOOLS


def test_plan_protocol_is_turn_scoped_and_orchestrator_forwards_policy(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orchestrator = HarnessOrchestrator(data_dir=tmp_path / "data", default_workspace=workspace)
    try:
        router = MagicMock()
        router.cloud_provider.is_available.return_value = True
        router.execute_routed_request.return_value = (
            MagicMock(),
            SimpleNamespace(text="<finish>Plan ready</finish>"),
        )
        router.get_context_compactor.return_value = None
        orchestrator.router = router

        result = orchestrator.run_agent_loop(
            goal="Design the bridge",
            workspace_root=workspace,
            mode="plan",
            demo_mode=False,
        )
        assert result["success"] is True
        call = next(
            call for call in router.execute_routed_request.call_args_list
            if call.kwargs.get("tools")
        )
        assert PLAN_WORKFLOW_INSTRUCTIONS not in call.kwargs["system_prompt"]
        assert PLAN_WORKFLOW_INSTRUCTIONS in call.kwargs["messages"][-1]["content"]
        tool_names = {item.get("name") or item.get("id") for item in call.kwargs["tools"]}
        assert "write_plan" in tool_names
        assert "write_file" not in tool_names
        task = orchestrator.ledger.list_tasks(limit=1)[0]
        assert task["mode"] == "plan"
        assert set(task["constraints"]["allowed_tools"]) == PLAN_MODE_ALLOWED_TOOLS
        assert build_plan_turn_directive("Design the bridge").endswith("Design the bridge")
    finally:
        orchestrator.shutdown()
