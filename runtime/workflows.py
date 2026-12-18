"""Durable multi-stage workflows: definitions, a SQLite run store and an engine.

A run is a set of stages with dependencies; stages either execute through an
injectable executor or wait for a human approval. Every transition is committed
before external work happens, so a new engine instance on the same database can
resume after a restart. Runs can be started manually, by cron schedule or by a
signed webhook.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

MAX_STAGES = 50
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

RUN_STATUSES = frozenset({"pending", "running", "waiting_approval", "succeeded", "failed", "canceled"})
STAGE_STATUSES = frozenset({"pending", "running", "waiting_approval", "succeeded", "failed", "skipped"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    workflow_id TEXT PRIMARY KEY,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    status TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    context_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS stage_runs (
    run_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    output_json TEXT,
    error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, stage_id)
);
CREATE TABLE IF NOT EXISTS stage_approvals (
    run_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL,
    PRIMARY KEY (run_id, stage_id)
);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_status ON workflow_runs(status, updated_at);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class WorkflowError(ValueError):
    """A workflow definition or transition is invalid."""


@dataclass(frozen=True)
class WorkflowStage:
    """One stage of a workflow."""

    stage_id: str
    goal: str = ""
    depends_on: tuple[str, ...] = ()
    requires_approval: bool = False

    @classmethod
    def from_dict(cls, raw: Any) -> WorkflowStage:
        if not isinstance(raw, dict):
            raise WorkflowError("stage must be an object")
        extra = set(raw) - {"stage_id", "goal", "depends_on", "requires_approval"}
        if extra:
            raise WorkflowError(f"stage has unsupported fields: {', '.join(sorted(extra))}")
        stage_id = raw.get("stage_id")
        if not isinstance(stage_id, str) or not _ID_RE.fullmatch(stage_id):
            raise WorkflowError("stage_id must be a lowercase identifier")
        depends_on = raw.get("depends_on", [])
        if not isinstance(depends_on, list) or any(not isinstance(item, str) for item in depends_on):
            raise WorkflowError("depends_on must be a list of stage ids")
        return cls(
            stage_id=stage_id,
            goal=str(raw.get("goal") or "")[:4000],
            depends_on=tuple(dict.fromkeys(depends_on)),
            requires_approval=bool(raw.get("requires_approval", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "goal": self.goal,
            "depends_on": list(self.depends_on),
            "requires_approval": self.requires_approval,
        }


@dataclass(frozen=True)
class WorkflowDefinition:
    """A validated workflow definition."""

    workflow_id: str
    name: str
    stages: tuple[WorkflowStage, ...]
    schedule: str = ""
    description: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> WorkflowDefinition:
        if not isinstance(raw, dict):
            raise WorkflowError("workflow must be an object")
        extra = set(raw) - {"workflow_id", "name", "stages", "schedule", "description"}
        if extra:
            raise WorkflowError(f"workflow has unsupported fields: {', '.join(sorted(extra))}")
        workflow_id = raw.get("workflow_id")
        if not isinstance(workflow_id, str) or not _ID_RE.fullmatch(workflow_id):
            raise WorkflowError("workflow_id must be a lowercase identifier")
        raw_stages = raw.get("stages")
        if not isinstance(raw_stages, list) or not raw_stages:
            raise WorkflowError("stages must be a non-empty list")
        if len(raw_stages) > MAX_STAGES:
            raise WorkflowError(f"at most {MAX_STAGES} stages are allowed")
        stages = tuple(WorkflowStage.from_dict(item) for item in raw_stages)
        ids = [stage.stage_id for stage in stages]
        if len(set(ids)) != len(ids):
            raise WorkflowError("stage ids must be unique")
        known = set(ids)
        for stage in stages:
            missing = set(stage.depends_on) - known
            if missing:
                raise WorkflowError(f"stage {stage.stage_id!r} depends on unknown stages: {sorted(missing)}")
            if stage.stage_id in stage.depends_on:
                raise WorkflowError(f"stage {stage.stage_id!r} cannot depend on itself")
        _assert_acyclic(stages)
        schedule = str(raw.get("schedule") or "").strip()
        if schedule:
            from harness_core.runtime.scheduler import CronParser

            if not CronParser(schedule).is_valid():
                raise WorkflowError(f"invalid schedule expression: {schedule!r}")
        return cls(
            workflow_id=workflow_id,
            name=str(raw.get("name") or workflow_id)[:200],
            stages=stages,
            schedule=schedule,
            description=str(raw.get("description") or "")[:1000],
        )

    def stage(self, stage_id: str) -> WorkflowStage:
        for stage in self.stages:
            if stage.stage_id == stage_id:
                return stage
        raise KeyError(f"unknown stage: {stage_id}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "name": self.name,
            "description": self.description,
            "schedule": self.schedule,
            "stages": [stage.to_dict() for stage in self.stages],
        }


def _assert_acyclic(stages: tuple[WorkflowStage, ...]) -> None:
    """Raise when the dependency graph has a cycle (Kahn's algorithm)."""
    remaining = {stage.stage_id: set(stage.depends_on) for stage in stages}
    while remaining:
        ready = [sid for sid, deps in remaining.items() if not deps]
        if not ready:
            raise WorkflowError(f"workflow stages have a dependency cycle: {sorted(remaining)}")
        for sid in ready:
            remaining.pop(sid)
        for deps in remaining.values():
            deps.difference_update(ready)


class WorkflowRunStore:
    """SQLite persistence for definitions, runs, stages and approvals."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def define(self, definition: WorkflowDefinition) -> None:
        now = _now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO workflows(workflow_id, definition_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(workflow_id) DO UPDATE SET"
                " definition_json = excluded.definition_json, updated_at = excluded.updated_at",
                (definition.workflow_id, json.dumps(definition.to_dict()), now, now),
            )

    def get_definition(self, workflow_id: str) -> WorkflowDefinition | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT definition_json FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        return WorkflowDefinition.from_dict(json.loads(row["definition_json"])) if row else None

    def list_definitions(self) -> list[WorkflowDefinition]:
        with self._lock:
            rows = self._conn.execute("SELECT definition_json FROM workflows ORDER BY workflow_id").fetchall()
        return [WorkflowDefinition.from_dict(json.loads(row["definition_json"])) for row in rows]

    def create_run(self, workflow_id: str, trigger: str, context: dict[str, Any]) -> dict[str, Any]:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        definition = self.get_definition(workflow_id)
        if definition is None:
            raise WorkflowError(f"unknown workflow: {workflow_id}")
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO workflow_runs(run_id, workflow_id, status, trigger, context_json, created_at, updated_at)"
                " VALUES (?, ?, 'pending', ?, ?, ?, ?)",
                (run_id, workflow_id, trigger, json.dumps(context), now, now),
            )
            for stage in definition.stages:
                self._conn.execute(
                    "INSERT INTO stage_runs(run_id, stage_id, status) VALUES (?, ?, 'pending')",
                    (run_id, stage.stage_id),
                )
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM workflow_runs WHERE run_id = ?", (run_id,)).fetchone()
            stages = self._conn.execute(
                "SELECT * FROM stage_runs WHERE run_id = ? ORDER BY stage_id", (run_id,)
            ).fetchall()
            approvals = self._conn.execute(
                "SELECT * FROM stage_approvals WHERE run_id = ?", (run_id,)
            ).fetchall()
        if row is None:
            raise KeyError(f"unknown run: {run_id}")
        run = dict(row)
        run["context"] = json.loads(run.pop("context_json") or "{}")
        run["stages"] = []
        for stage_row in stages:
            stage = dict(stage_row)
            stage["output"] = json.loads(stage.pop("output_json") or "null")
            run["stages"].append(stage)
        run["approvals"] = [dict(item) for item in approvals]
        return run

    def set_run_status(self, run_id: str, status: str, *, finished: bool = False) -> None:
        if status not in RUN_STATUSES:
            raise WorkflowError(f"invalid run status: {status}")
        now = _now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE workflow_runs SET status = ?, updated_at = ?, finished_at = ? WHERE run_id = ?",
                (status, now, now if finished else None, run_id),
            )

    def set_stage_status(
        self,
        run_id: str,
        stage_id: str,
        status: str,
        *,
        output: Any = None,
        error: str = "",
        attempt: int | None = None,
    ) -> None:
        if status not in STAGE_STATUSES:
            raise WorkflowError(f"invalid stage status: {status}")
        now = _now_iso()
        started = now if status == "running" else None
        finished = now if status in ("succeeded", "failed", "skipped") else None
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE stage_runs SET status = ?,"
                " started_at = COALESCE(?, started_at),"
                " finished_at = COALESCE(?, finished_at),"
                " output_json = COALESCE(?, output_json),"
                " error = ?,"
                " attempt = COALESCE(?, attempt)"
                " WHERE run_id = ? AND stage_id = ?",
                (
                    status,
                    started,
                    finished,
                    json.dumps(output) if output is not None else None,
                    str(error)[:2000],
                    attempt,
                    run_id,
                    stage_id,
                ),
            )

    def record_approval(
        self, run_id: str, stage_id: str, decision: str, *, reason: str = "", decided_by: str = ""
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO stage_approvals(run_id, stage_id, decision, reason, decided_by, decided_at)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(run_id, stage_id) DO UPDATE SET"
                " decision = excluded.decision, reason = excluded.reason,"
                " decided_by = excluded.decided_by, decided_at = excluded.decided_at",
                (run_id, stage_id, decision, reason[:1000], decided_by[:120], _now_iso()),
            )

    def last_trigger_at(self, workflow_id: str, *, trigger: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(created_at) AS last FROM workflow_runs WHERE workflow_id = ? AND trigger = ?",
                (workflow_id, trigger),
            ).fetchone()
        return row["last"] if row and row["last"] else None

    def list_runs(
        self, *, status: str | None = None, workflow_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if workflow_id:
            clauses.append("workflow_id = ?")
            params.append(workflow_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT run_id FROM workflow_runs{where} ORDER BY created_at DESC LIMIT ?",
                (*params, max(1, int(limit))),
            ).fetchall()
        return [self.get_run(row["run_id"]) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


Executor = Callable[[WorkflowStage, dict[str, Any]], dict[str, Any]]


@dataclass
class WorkflowEngine:
    """Drives durable workflows to completion (or an approval pause)."""

    store: WorkflowRunStore
    executor: Executor | None = None
    webhook_secret: str = ""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def define(self, definition: WorkflowDefinition) -> WorkflowDefinition:
        self.store.define(definition)
        return definition

    def start(
        self, workflow_id: str, *, trigger: str = "manual", context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            run = self.store.create_run(workflow_id, trigger, dict(context or {}))
            self.store.set_run_status(run["run_id"], "running")
            return self.store.get_run(run["run_id"])

    def _execute_stage(self, stage: WorkflowStage, context: dict[str, Any]) -> dict[str, Any]:
        if self.executor is None:
            return {"ok": True, "goal": stage.goal}
        result = self.executor(stage, context)
        if not isinstance(result, dict):
            return {"ok": True, "result": result}
        return result

    def step(self, run_id: str) -> dict[str, Any]:
        """Advance every ready stage once; returns the run afterwards."""
        with self._lock:
            run = self.store.get_run(run_id)
            if run["status"] in ("succeeded", "failed", "canceled"):
                return run
            stages = {item["stage_id"]: item for item in run["stages"]}
            definition = self.store.get_definition(run["workflow_id"])
            if definition is None:
                raise WorkflowError(f"workflow definition disappeared: {run['workflow_id']}")

            def update(stage_id: str, status: str, **kwargs: Any) -> None:
                self.store.set_stage_status(run_id, stage_id, status, **kwargs)
                stages[stage_id] = {**stages[stage_id], "status": status}

            for stage_id, stage_row in stages.items():
                if stage_row["status"] != "pending":
                    continue
                deps = [stages[dep]["status"] for dep in definition.stage(stage_id).depends_on]
                if any(status in ("failed", "skipped") for status in deps):
                    update(stage_id, "skipped", error="dependency failed")
                    continue
                if any(status != "succeeded" for status in deps):
                    continue
                stage = definition.stage(stage_id)
                if stage.requires_approval:
                    update(stage_id, "waiting_approval")
                    continue
                # Write-ahead: the running state is durable before the executor runs.
                update(stage_id, "running", attempt=int(stage_row["attempt"]) + 1)
                context = {
                    **run["context"],
                    "run_id": run_id,
                    "stage_id": stage_id,
                    "outputs": {
                        sid: item["output"] for sid, item in stages.items() if item["output"] is not None
                    },
                }
                try:
                    output = self._execute_stage(stage, context)
                except Exception as exc:  # a stage failure is recorded, never lost
                    update(stage_id, "failed", error=f"{type(exc).__name__}: {exc}")
                else:
                    update(stage_id, "succeeded", output=output)

            return self._reconcile(run_id)

    def _reconcile(self, run_id: str) -> dict[str, Any]:
        """Derive and persist the run status from its stage states.

        Pending stages whose dependencies failed are marked skipped here too, so
        a decision made through ``approve`` leaves the run in a consistent state
        without waiting for another step.
        """
        run = self.store.get_run(run_id)
        definition = self.store.get_definition(run["workflow_id"])
        stages = {item["stage_id"]: item for item in run["stages"]}
        changed = True
        while changed and definition is not None:
            changed = False
            for stage_id, row in stages.items():
                if row["status"] != "pending":
                    continue
                deps = [stages[dep]["status"] for dep in definition.stage(stage_id).depends_on]
                if any(status in ("failed", "skipped") for status in deps):
                    self.store.set_stage_status(run_id, stage_id, "skipped", error="dependency failed")
                    stages[stage_id] = {**row, "status": "skipped"}
                    changed = True
        statuses = [item["status"] for item in stages.values()]
        if any(status == "failed" for status in statuses):
            self.store.set_run_status(run_id, "failed", finished=True)
        elif any(status == "waiting_approval" for status in statuses):
            self.store.set_run_status(run_id, "waiting_approval")
        elif all(status in ("succeeded", "skipped") for status in statuses):
            self.store.set_run_status(run_id, "succeeded", finished=True)
        else:
            self.store.set_run_status(run_id, "running")
        return self.store.get_run(run_id)

    def run_until_blocked(self, run_id: str, *, max_steps: int = 200) -> dict[str, Any]:
        """Advance until the run waits for approval or reaches a terminal state."""
        run = self.store.get_run(run_id)
        for _ in range(max(1, int(max_steps))):
            if run["status"] in ("succeeded", "failed", "canceled", "waiting_approval"):
                return run
            progressed = run
            run = self.step(run_id)
            if run == progressed:
                return run
        return run

    def approve(
        self,
        run_id: str,
        stage_id: str,
        *,
        decision: str = "approve",
        reason: str = "",
        decided_by: str = "operator",
    ) -> dict[str, Any]:
        """Record an approval decision for a waiting stage."""
        clean = str(decision or "").strip().lower()
        if clean not in ("approve", "reject"):
            raise WorkflowError(f"invalid approval decision: {decision!r}")
        with self._lock:
            run = self.store.get_run(run_id)
            stage = next((item for item in run["stages"] if item["stage_id"] == stage_id), None)
            if stage is None:
                raise KeyError(f"unknown stage: {stage_id}")
            if stage["status"] != "waiting_approval":
                raise WorkflowError(f"stage {stage_id!r} is not waiting for approval")
            self.store.record_approval(run_id, stage_id, clean, reason=reason, decided_by=decided_by)
            if clean == "approve":
                self.store.set_stage_status(run_id, stage_id, "succeeded", output={"approved": True})
            else:
                self.store.set_stage_status(run_id, stage_id, "failed", error=f"rejected: {reason}"[:2000])
            return self._reconcile(run_id)

    def resume_all(self) -> list[str]:
        """Resume non-terminal runs after a restart (interrupted stages re-queue)."""
        resumed: list[str] = []
        for run in self.store.list_runs(status="running"):
            with self._lock:
                for stage in run["stages"]:
                    if stage["status"] == "running":
                        self.store.set_stage_status(
                            run["run_id"], stage["stage_id"], "pending", attempt=int(stage["attempt"])
                        )
            resumed.append(run["run_id"])
        return resumed

    def handle_webhook(self, workflow_id: str, raw_body: bytes, signature: str) -> dict[str, Any]:
        """Verify an HMAC-SHA256 signature and start a run with the JSON payload."""
        if not self.webhook_secret:
            raise PermissionError("webhook secret is not configured")
        expected = hmac.new(self.webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        provided = str(signature or "").strip()
        if provided.startswith("sha256="):
            provided = provided[len("sha256="):]
        if not hmac.compare_digest(provided, expected):
            raise PermissionError("invalid webhook signature")
        try:
            payload = json.loads(raw_body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkflowError(f"webhook body is not JSON: {exc}") from exc
        return self.start(workflow_id, trigger="webhook", context=payload if isinstance(payload, dict) else {})

    def scheduled_due(self, now: datetime | None = None) -> list[str]:
        """Workflow ids whose cron schedule is due."""
        from harness_core.runtime.scheduler import CronParser

        pivot = now or datetime.now(timezone.utc)
        due: list[str] = []
        for definition in self.store.list_definitions():
            if not definition.schedule:
                continue
            parser = CronParser(definition.schedule)
            if not parser.is_valid():
                continue
            last = _parse_ts(self.store.last_trigger_at(definition.workflow_id, trigger="schedule"))
            since = last or (pivot - timedelta(minutes=1))
            if parser.next_run_after(since) <= pivot:
                due.append(definition.workflow_id)
        return due

    def trigger_scheduled(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Start a scheduled run for every due workflow."""
        return [self.start(workflow_id, trigger="schedule") for workflow_id in self.scheduled_due(now)]

    def history(self, workflow_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_runs(workflow_id=workflow_id, limit=limit)
