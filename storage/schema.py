"""Ledger schema helpers, exception types, and DAG validation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from typing import Any


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(text: str | bytes) -> str:
    if isinstance(text, str):
        text = text.encode("utf-8")
    return hashlib.sha256(text).hexdigest()


def compute_event_hash(
    *,
    prev_hash: str,
    task_id: str,
    seq_no: int,
    event_type: str,
    prior_state: str | None,
    next_state: str | None,
    reason_code: str,
    workspace_tree_sha: str | None,
    payload_str: str,
    occurred_at: str,
) -> str:
    chain_material = (
        f"{prev_hash}|{task_id}|{seq_no}|{event_type}|{prior_state}|{next_state}|"
        f"{reason_code}|{workspace_tree_sha}|{payload_str}|{occurred_at}"
    )
    return sha256_hex(chain_material)


def normalize_query(sql: str, backend_type: str = "sqlite") -> str:
    """Translates parameter placeholders: converts '?' to '$1, $2, ...' for postgres,
    keeping '?' unchanged for sqlite. Ignores '?' inside single-quoted string literals."""
    if backend_type != "postgres":
        return sql
    out: list[str] = []
    param_idx = 1
    in_string = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            if in_string and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_string = not in_string
            out.append(ch)
            i += 1
        elif ch == "?" and not in_string:
            out.append(f"${param_idx}")
            param_idx += 1
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def normalize_param(val: Any) -> Any:
    """Normalizes query parameter for persistence across SQLite and PostgreSQL."""
    if isinstance(val, (dict, list)):
        return canonical_json(val)
    if hasattr(val, "value") and not isinstance(val, (int, float, str, bytes, bool)):
        return val.value
    return val


def validate_dag_topology(dag_nodes: list[Any]) -> None:
    """Reject cyclic, dangling, duplicate or empty DAG plans before persisting (B06).

    A plan with an unsatisfiable dependency cannot make progress; saving it only
    defers the failure to execution, where the old code silently ran an
    out-of-order node. Validation belongs at the persistence boundary.
    """
    if not dag_nodes:
        raise ValueError("DAG plan must contain at least one node")
    nodes = [n.to_dict() if hasattr(n, "to_dict") else dict(n) for n in dag_nodes]
    step_ids = [str(n.get("step_id") or "") for n in nodes]
    if any(not sid for sid in step_ids):
        raise ValueError("Every DAG node requires a non-empty step_id")
    if len(set(step_ids)) != len(step_ids):
        duplicates = sorted({sid for sid in step_ids if step_ids.count(sid) > 1})
        raise ValueError(f"Duplicate DAG step_id(s): {duplicates}")

    known = set(step_ids)
    graph: dict[str, list[str]] = {}
    for node, sid in zip(nodes, step_ids):
        deps = [str(d) for d in (node.get("depends_on") or [])]
        for dep in deps:
            if dep == sid:
                raise ValueError(f"DAG node '{sid}' depends on itself")
            if dep not in known:
                raise ValueError(f"DAG node '{sid}' depends on unknown step '{dep}'")
        graph[sid] = deps

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {sid: WHITE for sid in graph}

    def visit(sid: str, path: list[str]) -> None:
        color[sid] = GRAY
        for dep in graph[sid]:
            if color[dep] == GRAY:
                cycle = " -> ".join(path + [sid, dep])
                raise ValueError(f"Cyclic DAG dependency detected: {cycle}")
            if color[dep] == WHITE:
                visit(dep, path + [sid])
        color[sid] = BLACK

    for sid in graph:
        if color[sid] == WHITE:
            visit(sid, [])


class ClaimTransactionError(RuntimeError):
    """Raised when the claim transaction cannot be started (B42)."""


class ConcurrencyFenceError(RuntimeError):
    """Raised when a stale worker fencing token or version mismatch attempts a commit."""


class InvalidTransitionError(ValueError):
    """Raised when a state transition violates the PRD Section 9 state machine."""


class _SyncRunner:
    """Dedicated background event-loop runner for synchronous execution of asyncpg operations."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="ledger-sync-bridge")
        self._thread.start()

    def run(self, coro: Any) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()

    def close(self) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=2.0)


class ChainIntegrityReport(dict):
    """Result report from LedgerStore.verify_chain_integrity()."""

    @property
    def valid(self) -> bool:
        return bool(self.get("valid", False))

    @property
    def errors(self) -> list[str]:
        return list(self.get("errors", []))

    @property
    def tasks_checked(self) -> int:
        return int(self.get("tasks_checked", 0))

    @property
    def verified_events(self) -> int:
        return int(self.get("verified_events", 0))

    def __bool__(self) -> bool:
        return self.valid


