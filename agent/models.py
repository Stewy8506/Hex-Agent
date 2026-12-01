"""Core domain models, state machine enums, and typed contracts (PRD Sections 6, 9, 10, 12)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskState(str, Enum):
    SUBMITTED = "SUBMITTED"
    VALIDATING = "VALIDATING"
    QUEUED = "QUEUED"
    PLANNING = "PLANNING"
    READY = "READY"
    RUNNING = "RUNNING"
    SPECULATING = "SPECULATING"
    VERIFYING = "VERIFYING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
    RETRY_WAIT = "RETRY_WAIT"
    PAUSED = "PAUSED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"

    @property
    def is_terminal(self) -> bool:
        return self in {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.REJECTED,
            TaskState.CANCELED,
            TaskState.EXPIRED,
        }


VALID_TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState.SUBMITTED: {
        TaskState.VALIDATING,
        TaskState.REJECTED,
        TaskState.CANCELED,
    },
    TaskState.VALIDATING: {
        TaskState.QUEUED,
        TaskState.RUNNING,  # Fast-Path R0/R1 bypass
        TaskState.REJECTED,
        TaskState.NEEDS_ATTENTION,
        TaskState.CANCELED,
    },
    TaskState.QUEUED: {
        TaskState.PLANNING,
        TaskState.READY,
        TaskState.RUNNING,  # Fast-Path R0/R1 bypass
        TaskState.PAUSED,
        TaskState.CANCELED,
        TaskState.EXPIRED,
    },
    TaskState.PLANNING: {
        TaskState.READY,
        TaskState.WAITING_APPROVAL,
        TaskState.NEEDS_ATTENTION,
        TaskState.PAUSED,
        TaskState.CANCELED,
        TaskState.FAILED,
    },
    TaskState.READY: {
        TaskState.RUNNING,
        TaskState.SPECULATING,
        TaskState.WAITING_APPROVAL,
        TaskState.PAUSED,
        TaskState.CANCELED,
        TaskState.EXPIRED,
    },
    TaskState.RUNNING: {
        TaskState.QUEUED,  # Lease expiration handover
        TaskState.VERIFYING,
        TaskState.SPECULATING,
        TaskState.WAITING_APPROVAL,
        TaskState.NEEDS_ATTENTION,
        TaskState.RETRY_WAIT,
        TaskState.PAUSED,
        TaskState.CANCELED,
        TaskState.FAILED,
        TaskState.EXPIRED,
    },
    TaskState.SPECULATING: {
        TaskState.VERIFYING,
        TaskState.RUNNING,
        TaskState.NEEDS_ATTENTION,
        TaskState.PAUSED,
        TaskState.CANCELED,
        TaskState.FAILED,
    },
    TaskState.VERIFYING: {
        TaskState.QUEUED,  # Lease expiration handover
        TaskState.SUCCEEDED,
        TaskState.RUNNING,  # Bounded repair on DAG subgraph
        TaskState.WAITING_APPROVAL,
        TaskState.NEEDS_ATTENTION,
        TaskState.FAILED,
        TaskState.CANCELED,
    },
    TaskState.WAITING_APPROVAL: {
        TaskState.QUEUED,
        TaskState.READY,
        TaskState.RUNNING,
        TaskState.VERIFYING,
        TaskState.REJECTED,
        TaskState.CANCELED,
        TaskState.EXPIRED,
    },
    TaskState.NEEDS_ATTENTION: {
        TaskState.QUEUED,
        TaskState.PLANNING,
        TaskState.READY,
        TaskState.RUNNING,
        TaskState.CANCELED,
        TaskState.FAILED,
    },
    TaskState.RETRY_WAIT: {
        TaskState.QUEUED,
        TaskState.RUNNING,
        TaskState.FAILED,
        TaskState.CANCELED,
        TaskState.EXPIRED,
    },
    TaskState.PAUSED: {
        TaskState.QUEUED,
        TaskState.READY,
        TaskState.RUNNING,
        TaskState.CANCELED,
        TaskState.EXPIRED,
    },
    TaskState.SUCCEEDED: set(),
    TaskState.FAILED: set(),
    TaskState.REJECTED: set(),
    TaskState.CANCELED: set(),
    TaskState.EXPIRED: set(),
}


class RiskClass(str, Enum):
    R0 = "R0"  # Read task metadata, inspect non-sensitive local files (Fast-Path eligible)
    R1 = "R1"  # Read project files, query Graphify, approved read-only APIs (Fast-Path eligible)
    R2 = "R2"  # Modify workspace files in CoW sandbox, run bounded local build/test
    R3 = "R3"  # External writes, deployments, git push, overriding Medium SkillSpector warning
    R4 = "R4"  # Secret/policy changes, disabling audit, bypassing High/Critical blocks (Deny)


class PolicyDecisionType(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"


class ExecutionMode(str, Enum):
    STANDARD = "standard"
    FAST_PATH = "fast_path"


PLAN_MODE_ALLOWED_TOOLS: frozenset[str] = frozenset({
    "read_file",
    "list_files",
    "search_files",
    "query_graphify",
    "web_search",
    "web_extract",
    "session_search",
    "lsp_diagnostics",
    "lsp_definition",
    "lsp_references",
    "lsp_hover",
    "todo",
    "clarify",
    "write_plan",
    "memory",
    "delegate",
})


CHAT_MODE_ALLOWED_TOOLS: frozenset[str] = frozenset({
    "web_search",
    "web_extract",
    "memory",
    "clarify",
})


def normalize_task_mode(raw: Any) -> str:
    mode = str(raw or "agent").strip().lower()
    if mode == "ask":
        mode = "plan"
    if mode not in ("plan", "agent", "code", "chat"):
        raise ValueError(f"Invalid mode {raw!r}: expected one of plan, agent, code, chat")
    return mode


@dataclass
class TaskBudget:
    """Execution constraints and financial/retry ceilings for autonomous task workflows."""

    max_steps: int = 20
    max_tool_calls: int = 50
    max_retries_per_step: int = 2  # Autonomous repair ceiling before escalation to NEEDS_ATTENTION
    max_speculative_branches: int = 2
    max_wall_seconds: int = 1800
    max_cost_usd: float = 2.0  # Hard cost limit triggering forensic CoW snapshot and NEEDS_ATTENTION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | TaskBudget | None) -> TaskBudget:
        if not data:
            return cls()
        if isinstance(data, cls):
            return data
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


@dataclass
class PlanNode:
    step_id: str
    title: str
    tool_id: str
    args: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    risk_class: str = "R1"
    acceptance_check: str = "exit_code == 0"
    side_effects: list[str] = field(default_factory=list)
    status: str = "PENDING"  # PENDING | COMPLETED | FAILED | INVALIDATED

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def select_runnable_step(
    dag_nodes: list[dict[str, Any]], completed_step_ids: set[str]
) -> tuple[dict[str, Any] | None, dict[str, list[str]]]:
    """Return the next runnable DAG node, or the unsatisfied-dependency map (B06).

    A node is runnable when every dependency is completed. When no node is
    runnable the caller must stop and surface the unresolved graph: falling back
    to an arbitrary pending node violates dependency ordering.
    """
    pending = [n for n in dag_nodes if n.get("step_id") not in completed_step_ids]
    for node in dag_nodes:
        sid = node.get("step_id")
        if sid in completed_step_ids and not node.get("has_unsealed_calls"):
            continue
        deps = node.get("depends_on") or []
        if all(dep in completed_step_ids for dep in deps):
            return node, {}
    unresolved = {
        str(n.get("step_id")): [
            str(dep) for dep in (n.get("depends_on") or []) if dep not in completed_step_ids
        ]
        for n in pending
    }
    return None, {sid: deps for sid, deps in unresolved.items() if deps}


@dataclass
class TaskSubmitRequest:
    goal: str
    project_id: str = "default"
    priority: int = 50
    deadline_at: str | None = None
    deliverable: str = "proof_bundle"
    constraints: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, Any] = field(default_factory=dict)
    execution_mode: str = "auto"  # 'standard' | 'fast_path' | 'auto'
    mode: str = "agent"  # 'plan' | 'agent' | 'code'
    approval_policy: str = "default"
    idempotency_key: str | None = None
    workspace_root: str | None = None
    steps: list[dict[str, Any]] | None = None
    skill_id: str | None = None
    parent_task_id: str | None = None
    pinned: bool = False

    def __post_init__(self) -> None:
        self.mode = normalize_task_mode(self.mode)
