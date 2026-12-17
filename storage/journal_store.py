"""LedgerStore mixin for events, hash-chain verification, plans, tool-call journal, and proofs."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from harness_core.core.models import (
    VALID_TRANSITIONS,
    TaskState,
    normalize_task_mode,
    utcnow_iso,
)

from .schema import (
    ChainIntegrityReport,
    ClaimTransactionError,
    ConcurrencyFenceError,
    InvalidTransitionError,
    canonical_json,
    compute_event_hash,
    normalize_param,
    normalize_query,
    sha256_hex,
    validate_dag_topology,
)

_logger = logging.getLogger(__name__)


class LedgerJournalMixin:

    def record_event(
        self,
        task_id: str,
        event_type: str,
        *,
        reason_code: str,
        actor: str = "orchestrator",
        attempt_id: str | None = None,
        workspace_tree_sha: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.record_event_async,
                task_id,
                event_type,
                reason_code=reason_code,
                actor=actor,
                attempt_id=attempt_id,
                workspace_tree_sha=workspace_tree_sha,
                payload=payload,
            )
        with self._lock:
            row = self.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"Task not found: {task_id}")
            ev = self._append_event_locked(
                task_id=task_id,
                attempt_id=attempt_id,
                event_type=event_type,
                prior_state=row["status"],
                next_state=row["status"],
                reason_code=reason_code,
                workspace_tree_sha=workspace_tree_sha or row["active_workspace_tree_sha"],
                policy_version=row["policy_snapshot_id"],
                payload=payload or {},
                actor=actor,
            )
            self.conn.commit()
            return ev

    record_task_event = record_event

    async def record_event_async(
        self,
        task_id: str,
        event_type: str,
        *,
        reason_code: str,
        actor: str = "orchestrator",
        attempt_id: str | None = None,
        workspace_tree_sha: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.record_event,
                task_id,
                event_type,
                reason_code=reason_code,
                actor=actor,
                attempt_id=attempt_id,
                workspace_tree_sha=workspace_tree_sha,
                payload=payload,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1", task_id)
                if not row:
                    raise KeyError(f"Task not found: {task_id}")
                ev = await self._append_event_async_conn(
                    conn=conn,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    event_type=event_type,
                    prior_state=row["status"],
                    next_state=row["status"],
                    reason_code=reason_code,
                    workspace_tree_sha=workspace_tree_sha or row["active_workspace_tree_sha"],
                    policy_version=row["policy_snapshot_id"],
                    payload=payload or {},
                    actor=actor,
                )
                return ev

    def _append_event_locked(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        event_type: str,
        prior_state: str | None,
        next_state: str | None,
        reason_code: str,
        workspace_tree_sha: str | None,
        policy_version: str,
        payload: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        last = self.conn.execute(
            "SELECT sequence_no, event_sha256 FROM task_events WHERE task_id = ? ORDER BY sequence_no DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        seq_no = (int(last["sequence_no"]) + 1) if last else 1
        prev_hash = last["event_sha256"] if last else ("0" * 64)
        event_id = f"evt_{uuid.uuid4().hex[:12]}"
        correlation_id = f"cor_{uuid.uuid4().hex[:10]}"
        now = utcnow_iso()
        payload_str = canonical_json(payload)

        event_sha = compute_event_hash(
            prev_hash=prev_hash,
            task_id=task_id,
            seq_no=seq_no,
            event_type=event_type,
            prior_state=prior_state,
            next_state=next_state,
            reason_code=reason_code,
            workspace_tree_sha=workspace_tree_sha,
            payload_str=payload_str,
            occurred_at=now,
        )

        self.conn.execute(
            """
            INSERT INTO task_events (
                event_id, task_id, attempt_id, sequence_no, event_type,
                prior_state, next_state, reason_code, workspace_tree_sha,
                policy_version, payload_json, actor, occurred_at,
                correlation_id, event_sha256
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                task_id,
                attempt_id,
                seq_no,
                event_type,
                prior_state,
                next_state,
                reason_code,
                workspace_tree_sha,
                policy_version,
                payload_str,
                actor,
                now,
                correlation_id,
                event_sha,
            ),
        )
        return {
            "event_id": event_id,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "sequence_no": seq_no,
            "event_type": event_type,
            "prior_state": prior_state,
            "next_state": next_state,
            "reason_code": reason_code,
            "workspace_tree_sha": workspace_tree_sha,
            "payload": payload,
            "actor": actor,
            "occurred_at": now,
            "correlation_id": correlation_id,
            "event_sha256": event_sha,
        }

    async def _append_event_async_conn(
        self,
        *,
        conn: Any,
        task_id: str,
        attempt_id: str | None,
        event_type: str,
        prior_state: str | None,
        next_state: str | None,
        reason_code: str,
        workspace_tree_sha: str | None,
        policy_version: str,
        payload: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        last = await conn.fetchrow(
            "SELECT sequence_no, event_sha256 FROM task_events WHERE task_id = $1 ORDER BY sequence_no DESC LIMIT 1",
            task_id,
        )
        seq_no = (int(last["sequence_no"]) + 1) if last else 1
        prev_hash = str(last["event_sha256"]) if last else ("0" * 64)
        event_id = f"evt_{uuid.uuid4().hex[:12]}"
        correlation_id = f"cor_{uuid.uuid4().hex[:10]}"
        now = utcnow_iso()
        payload_str = canonical_json(payload)

        event_sha = compute_event_hash(
            prev_hash=prev_hash,
            task_id=task_id,
            seq_no=seq_no,
            event_type=event_type,
            prior_state=prior_state,
            next_state=next_state,
            reason_code=reason_code,
            workspace_tree_sha=workspace_tree_sha,
            payload_str=payload_str,
            occurred_at=now,
        )

        await conn.execute(
            """
            INSERT INTO task_events (
                event_id, task_id, attempt_id, sequence_no, event_type,
                prior_state, next_state, reason_code, workspace_tree_sha,
                policy_version, payload_json, actor, occurred_at,
                correlation_id, event_sha256
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
            """,
            event_id,
            task_id,
            attempt_id,
            seq_no,
            event_type,
            prior_state,
            next_state,
            reason_code,
            workspace_tree_sha,
            policy_version,
            payload_str,
            actor,
            now,
            correlation_id,
            event_sha,
        )
        return {
            "event_id": event_id,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "sequence_no": seq_no,
            "event_type": event_type,
            "prior_state": prior_state,
            "next_state": next_state,
            "reason_code": reason_code,
            "workspace_tree_sha": workspace_tree_sha,
            "payload": payload,
            "actor": actor,
            "occurred_at": now,
            "correlation_id": correlation_id,
            "event_sha256": event_sha,
        }

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_task_async, task_id)
        with self._lock:
            row = self.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            d = self._row_to_dict(row)
            if d and d.get("deliverable") and not d.get("result"):
                d["result"] = d["deliverable"]
            return d

    async def get_task_async(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_task, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1", task_id)
            d = self._row_to_dict(row)
            if d and d.get("deliverable") and not d.get("result"):
                d["result"] = d["deliverable"]
            return d

    def get_project_task_sequence(self, task_id: str, project_id: str | None = None) -> int:
        """Return 1-based sequential task index for this task within its project.
        Uses deterministic (created_at, task_id) tie-breaking for stability under identical timestamps.
        """
        if self.backend_type == "postgres":
            return self._run_sync(self.get_project_task_sequence_async, task_id, project_id)
        with self._lock:
            row = self.conn.execute("SELECT project_id, created_at FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                return 1
            proj = project_id or (row[0] if isinstance(row, (list, tuple)) else row["project_id"]) or "default"
            created_at = row[1] if isinstance(row, (list, tuple)) else row["created_at"]
            c_row = self.conn.execute(
                """
                SELECT COUNT(*) FROM tasks 
                WHERE (project_id = ? OR (project_id IS NULL AND ? = 'default'))
                  AND (created_at < ? OR (created_at = ? AND task_id <= ?))
                """,
                (proj, proj, created_at, created_at, task_id),
            ).fetchone()
            seq = int(c_row[0]) if c_row and c_row[0] is not None else 1
            return max(1, seq)

    def count_project_tasks(self, project_id: str) -> int:
        """Return the authoritative task count for a stable project ID."""
        if self.backend_type == "postgres":
            return self._run_sync(self.count_project_tasks_async, project_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE project_id = ?", (project_id,)
            ).fetchone()
            return int(row[0]) if row else 0

    async def count_project_tasks_async(self, project_id: str) -> int:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.count_project_tasks, project_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            count = await conn.fetchval("SELECT COUNT(*) FROM tasks WHERE project_id = $1", project_id)
            return int(count or 0)

    async def get_project_task_sequence_async(self, task_id: str, project_id: str | None = None) -> int:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_project_task_sequence, task_id, project_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT project_id, created_at FROM tasks WHERE task_id = $1", task_id)
            if not row:
                return 1
            proj = project_id or row["project_id"] or "default"
            created_at = row["created_at"]
            cnt = await conn.fetchval(
                """
                SELECT COUNT(*) FROM tasks 
                WHERE (project_id = $1 OR (project_id IS NULL AND $1 = 'default'))
                  AND (created_at < $2 OR (created_at = $2 AND task_id <= $3))
                """,
                proj,
                created_at,
                task_id,
            )
            seq = int(cnt) if cnt is not None else 1
            return max(1, seq)

    def list_tasks(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_tasks_async, status, limit)
        with self._lock:
            if status:
                rows = self.conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_tasks_async(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_tasks, status, limit)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            if status:
                rows = await conn.fetch(
                    "SELECT * FROM tasks WHERE status = $1 ORDER BY created_at DESC LIMIT $2",
                    status,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT $1", limit
                )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def list_events(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_events_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY sequence_no ASC",
                (task_id,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_events_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_events, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM task_events WHERE task_id = $1 ORDER BY sequence_no ASC",
                task_id,
            )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def verify_chain_integrity(self, task_id: str | None = None) -> ChainIntegrityReport:
        """Verifies cryptographic hash chain integrity across all or specific task events.

        Checks:
        1. Sequence continuity (sequence_no 1, 2, ... with no gaps).
        2. Correct previous hash linking (starts with 64 zeroes, links to preceding event_sha256).
        3. Cryptographic hash validity: recomputes SHA-256 over all event metadata and payload.

        Returns:
            ChainIntegrityReport (evaluates to True if valid, False if compromised).
        """
        if self.backend_type == "postgres":
            return self._run_sync(self.verify_chain_integrity_async, task_id)

        with self._lock:
            if task_id:
                rows = self.conn.execute(
                    "SELECT task_id, sequence_no, event_type, prior_state, next_state, "
                    "reason_code, workspace_tree_sha, payload_json, occurred_at, correlation_id, event_sha256 "
                    "FROM task_events WHERE task_id = ? ORDER BY sequence_no ASC",
                    (task_id,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT task_id, sequence_no, event_type, prior_state, next_state, "
                    "reason_code, workspace_tree_sha, payload_json, occurred_at, correlation_id, event_sha256 "
                    "FROM task_events ORDER BY task_id ASC, sequence_no ASC"
                ).fetchall()

            return self._verify_event_rows(rows)

    async def verify_chain_integrity_async(
        self, task_id: str | None = None
    ) -> ChainIntegrityReport:
        """Asynchronously verifies cryptographic hash chain integrity across task events."""
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.verify_chain_integrity, task_id)

        pool = await self.get_pool()
        async with pool.acquire() as conn:
            if task_id:
                rows = await conn.fetch(
                    "SELECT task_id, sequence_no, event_type, prior_state, next_state, "
                    "reason_code, workspace_tree_sha, payload_json, occurred_at, correlation_id, event_sha256 "
                    "FROM task_events WHERE task_id = $1 ORDER BY sequence_no ASC",
                    task_id,
                )
            else:
                rows = await conn.fetch(
                    "SELECT task_id, sequence_no, event_type, prior_state, next_state, "
                    "reason_code, workspace_tree_sha, payload_json, occurred_at, correlation_id, event_sha256 "
                    "FROM task_events ORDER BY task_id ASC, sequence_no ASC"
                )
            return self._verify_event_rows(rows)

    def _verify_event_rows(self, rows: list[Any]) -> ChainIntegrityReport:
        tasks_seen: set[str] = set()
        verified_events = 0
        errors: list[str] = []
        current_task_id: str | None = None
        prev_hash = "0" * 64
        expected_seq = 1

        for r in rows:
            t_id = str(r["task_id"])
            seq_no = int(r["sequence_no"])
            stored_hash = str(r["event_sha256"])

            if t_id != current_task_id:
                current_task_id = t_id
                tasks_seen.add(t_id)
                prev_hash = "0" * 64
                expected_seq = 1

            if seq_no != expected_seq:
                errors.append(
                    f"Task {t_id}: sequence discontinuity (expected {expected_seq}, found {seq_no})"
                )

            payload_raw = r["payload_json"]
            payload_str = payload_raw if isinstance(payload_raw, str) else canonical_json(payload_raw)

            recomputed_hash = compute_event_hash(
                prev_hash=prev_hash,
                task_id=t_id,
                seq_no=seq_no,
                event_type=str(r["event_type"]),
                prior_state=r["prior_state"],
                next_state=r["next_state"],
                reason_code=str(r["reason_code"]),
                workspace_tree_sha=r["workspace_tree_sha"],
                payload_str=payload_str,
                occurred_at=str(r["occurred_at"]),
            )

            if recomputed_hash != stored_hash:
                errors.append(
                    f"Task {t_id} event seq {seq_no}: hash mismatch "
                    f"(computed {recomputed_hash}, stored {stored_hash})"
                )

            prev_hash = stored_hash
            expected_seq = seq_no + 1
            verified_events += 1

        return ChainIntegrityReport({
            "valid": len(errors) == 0,
            "tasks_checked": len(tasks_seen),
            "verified_events": verified_events,
            "errors": errors,
        })

    def save_plan(
        self,
        task_id: str,
        dag_nodes: list[dict[str, Any]],
        *,
        blast_radius_checks: list[str] | None = None,
        created_by: str = "orchestrator",
        rationale: str = "Initial DAG plan",
    ) -> dict[str, Any]:
        validate_dag_topology(dag_nodes)
        if self.backend_type == "postgres":
            return self._run_sync(
                self.save_plan_async,
                task_id,
                dag_nodes,
                blast_radius_checks=blast_radius_checks,
                created_by=created_by,
                rationale=rationale,
            )
        with self._lock:
            last = self.conn.execute(
                "SELECT MAX(revision) AS max_rev FROM plans WHERE task_id = ?", (task_id,)
            ).fetchone()
            prev_rev = int(last["max_rev"]) if (last and last["max_rev"] is not None) else None
            rev = (prev_rev + 1) if prev_rev is not None else 1
            plan_id = f"pln_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            serialized_nodes = [
                n.to_dict() if hasattr(n, "to_dict") else dict(n)
                for n in dag_nodes
            ]

            self.conn.execute(
                """
                INSERT INTO plans (
                    plan_id, task_id, revision, dag_json, blast_radius_checks_json,
                    created_by, rationale, created_at, supersedes_revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan_id,
                    task_id,
                    rev,
                    canonical_json(serialized_nodes),
                    canonical_json(blast_radius_checks or []),
                    created_by,
                    rationale,
                    now,
                    prev_rev,
                ),
            )
            self.conn.commit()
            return self.get_latest_plan(task_id)  # type: ignore[return-value]

    async def save_plan_async(
        self,
        task_id: str,
        dag_nodes: list[dict[str, Any]],
        *,
        blast_radius_checks: list[str] | None = None,
        created_by: str = "orchestrator",
        rationale: str = "Initial DAG plan",
    ) -> dict[str, Any]:
        validate_dag_topology(dag_nodes)
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.save_plan,
                task_id,
                dag_nodes,
                blast_radius_checks=blast_radius_checks,
                created_by=created_by,
                rationale=rationale,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                last = await conn.fetchrow(
                    "SELECT MAX(revision) AS max_rev FROM plans WHERE task_id = $1", task_id
                )
                prev_rev = int(last["max_rev"]) if (last and last["max_rev"] is not None) else None
                rev = (prev_rev + 1) if prev_rev is not None else 1
                plan_id = f"pln_{uuid.uuid4().hex[:12]}"
                now = utcnow_iso()
                serialized_nodes = [
                    n.to_dict() if hasattr(n, "to_dict") else dict(n)
                    for n in dag_nodes
                ]

                await conn.execute(
                    """
                    INSERT INTO plans (
                        plan_id, task_id, revision, dag_json, blast_radius_checks_json,
                        created_by, rationale, created_at, supersedes_revision
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    """,
                    plan_id,
                    task_id,
                    rev,
                    canonical_json(serialized_nodes),
                    canonical_json(blast_radius_checks or []),
                    created_by,
                    rationale,
                    now,
                    prev_rev,
                )
                row = await conn.fetchrow(
                    "SELECT * FROM plans WHERE task_id = $1 ORDER BY revision DESC LIMIT 1",
                    task_id,
                )
                return self._row_to_dict(row)  # type: ignore[return-value]

    def get_latest_plan(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_latest_plan_async, task_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM plans WHERE task_id = ? ORDER BY revision DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return self._row_to_dict(row)

    async def get_latest_plan_async(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_latest_plan, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM plans WHERE task_id = $1 ORDER BY revision DESC LIMIT 1",
                task_id,
            )
            return self._row_to_dict(row)

    def get_plan_revision(self, task_id: str, revision: int) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_plan_revision_async, task_id, revision)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM plans WHERE task_id = ? AND revision = ?",
                (task_id, revision),
            ).fetchone()
            return self._row_to_dict(row)

    async def get_plan_revision_async(self, task_id: str, revision: int) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_plan_revision, task_id, revision)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM plans WHERE task_id = $1 AND revision = $2",
                task_id,
                revision,
            )
            return self._row_to_dict(row)

    def list_plans(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_plans_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM plans WHERE task_id = ? ORDER BY revision ASC",
                (task_id,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_plans_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_plans, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM plans WHERE task_id = $1 ORDER BY revision ASC",
                task_id,
            )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def append_blast_radius_checks(self, task_id: str, checks: list[str], warning_summary: str) -> dict[str, Any] | None:
        """FR-036a: Dynamically append impacted downstream tests/typechecks to active plan."""
        if self.backend_type == "postgres":
            return self._run_sync(self.append_blast_radius_checks_async, task_id, checks, warning_summary)
        with self._lock:
            plan = self.get_latest_plan(task_id)
            if not plan:
                return None
            existing = list(plan.get("blast_radius_checks") or [])
            for c in checks:
                if c not in existing:
                    existing.append(c)
            self.conn.execute(
                "UPDATE plans SET blast_radius_checks_json = ? WHERE plan_id = ?",
                (canonical_json(existing), plan["plan_id"]),
            )
            self._append_event_locked(
                task_id=task_id,
                attempt_id=None,
                event_type="AST_BLAST_RADIUS_INTERCEPTED",
                prior_state=None,
                next_state=None,
                reason_code="DOWNSTREAM_CALLERS_DETECTED",
                workspace_tree_sha=None,
                policy_version="pol-v1.3",
                payload={"warning": warning_summary, "pinned_checks": existing},
                actor="graphify_interceptor",
            )
            self.conn.commit()
            return self.get_latest_plan(task_id)

    async def append_blast_radius_checks_async(self, task_id: str, checks: list[str], warning_summary: str) -> dict[str, Any] | None:
        """FR-036a: Dynamically append impacted downstream tests/typechecks to active plan."""
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.append_blast_radius_checks, task_id, checks, warning_summary)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM plans WHERE task_id = $1 ORDER BY revision DESC LIMIT 1",
                    task_id,
                )
                plan = self._row_to_dict(row)
                if not plan:
                    return None
                existing = list(plan.get("blast_radius_checks") or [])
                for c in checks:
                    if c not in existing:
                        existing.append(c)
                await conn.execute(
                    "UPDATE plans SET blast_radius_checks_json = $1 WHERE plan_id = $2",
                    canonical_json(existing),
                    plan["plan_id"],
                )
                await self._append_event_async_conn(
                    conn=conn,
                    task_id=task_id,
                    attempt_id=None,
                    event_type="AST_BLAST_RADIUS_INTERCEPTED",
                    prior_state=None,
                    next_state=None,
                    reason_code="DOWNSTREAM_CALLERS_DETECTED",
                    workspace_tree_sha=None,
                    policy_version="pol-v1.3",
                    payload={"warning": warning_summary, "pinned_checks": existing},
                    actor="graphify_interceptor",
                )
                updated = await conn.fetchrow(
                    "SELECT * FROM plans WHERE task_id = $1 ORDER BY revision DESC LIMIT 1",
                    task_id,
                )
                return self._row_to_dict(updated)

    def create_checkpoint(
        self,
        task_id: str,
        attempt_id: str,
        plan_revision: int,
        completed_steps: list[str],
        pending_steps: list[str],
        workspace_tree_sha: str,
        snapshot_path: str,
        artifact_uri: str | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.create_checkpoint_async,
                task_id,
                attempt_id,
                plan_revision,
                completed_steps,
                pending_steps,
                workspace_tree_sha,
                snapshot_path,
                artifact_uri=artifact_uri,
            )
        with self._lock:
            checkpoint_id = f"chk_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            digest = sha256_hex(
                f"{task_id}|{attempt_id}|{plan_revision}|{canonical_json(completed_steps)}|"
                f"{canonical_json(pending_steps)}|{workspace_tree_sha}|{snapshot_path}"
            )
            self.conn.execute(
                """
                INSERT INTO checkpoints (
                    checkpoint_id, task_id, attempt_id, plan_revision,
                    completed_steps_json, pending_steps_json, workspace_tree_sha,
                    snapshot_path, artifact_uri, sha256, schema_version, created_at, validity
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '1.0', ?, 'VALID')
                """,
                (
                    checkpoint_id,
                    task_id,
                    attempt_id,
                    plan_revision,
                    canonical_json(completed_steps),
                    canonical_json(pending_steps),
                    workspace_tree_sha,
                    snapshot_path,
                    artifact_uri,
                    digest,
                    now,
                ),
            )
            self.conn.execute(
                "UPDATE tasks SET active_workspace_tree_sha = ?, updated_at = ? WHERE task_id = ?",
                (workspace_tree_sha, now, task_id),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ?", (checkpoint_id,)
            ).fetchone()
            return self._row_to_dict(row)  # type: ignore[return-value]

    async def create_checkpoint_async(
        self,
        task_id: str,
        attempt_id: str,
        plan_revision: int,
        completed_steps: list[str],
        pending_steps: list[str],
        workspace_tree_sha: str,
        snapshot_path: str,
        artifact_uri: str | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.create_checkpoint,
                task_id,
                attempt_id,
                plan_revision,
                completed_steps,
                pending_steps,
                workspace_tree_sha,
                snapshot_path,
                artifact_uri=artifact_uri,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                checkpoint_id = f"chk_{uuid.uuid4().hex[:12]}"
                now = utcnow_iso()
                digest = sha256_hex(
                    f"{task_id}|{attempt_id}|{plan_revision}|{canonical_json(completed_steps)}|"
                    f"{canonical_json(pending_steps)}|{workspace_tree_sha}|{snapshot_path}"
                )
                await conn.execute(
                    """
                    INSERT INTO checkpoints (
                        checkpoint_id, task_id, attempt_id, plan_revision,
                        completed_steps_json, pending_steps_json, workspace_tree_sha,
                        snapshot_path, artifact_uri, sha256, schema_version, created_at, validity
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, '1.0', $11, 'VALID')
                    """,
                    checkpoint_id,
                    task_id,
                    attempt_id,
                    plan_revision,
                    canonical_json(completed_steps),
                    canonical_json(pending_steps),
                    workspace_tree_sha,
                    snapshot_path,
                    artifact_uri,
                    digest,
                    now,
                )
                await conn.execute(
                    "UPDATE tasks SET active_workspace_tree_sha = $1, updated_at = $2 WHERE task_id = $3",
                    workspace_tree_sha,
                    now,
                    task_id,
                )
                row = await conn.fetchrow("SELECT * FROM checkpoints WHERE checkpoint_id = $1", checkpoint_id)
                return self._row_to_dict(row)  # type: ignore[return-value]

    def get_latest_checkpoint(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_latest_checkpoint_async, task_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM checkpoints WHERE task_id = ? AND validity = 'VALID' ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return self._row_to_dict(row)

    async def get_latest_checkpoint_async(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_latest_checkpoint, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM checkpoints WHERE task_id = $1 AND validity = 'VALID' ORDER BY created_at DESC LIMIT 1",
                task_id,
            )
            return self._row_to_dict(row)

    def find_sealed_tool_call(
        self,
        task_id: str,
        step_id: str,
        tool_id: str,
        canonical_args_hash: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.find_sealed_tool_call_async,
                task_id,
                step_id,
                tool_id,
                canonical_args_hash,
                idempotency_key,
            )
        with self._lock:
            row = self.conn.execute(
                """
                SELECT * FROM tool_calls
                WHERE task_id = ? AND step_id = ? AND tool_id = ?
                  AND (canonical_args_hash = ? OR idempotency_key = ?)
                  AND status = 'SEALED'
                ORDER BY started_at ASC LIMIT 1
                """,
                (task_id, step_id, tool_id, canonical_args_hash, idempotency_key),
            ).fetchone()
            return self._row_to_dict(row)

    async def find_sealed_tool_call_async(
        self,
        task_id: str,
        step_id: str,
        tool_id: str,
        canonical_args_hash: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.find_sealed_tool_call,
                task_id,
                step_id,
                tool_id,
                canonical_args_hash,
                idempotency_key,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT * FROM tool_calls
                WHERE task_id = $1 AND step_id = $2 AND tool_id = $3
                  AND (canonical_args_hash = $4 OR idempotency_key = $5)
                  AND status = 'SEALED'
                ORDER BY started_at ASC LIMIT 1
                """,
                task_id,
                step_id,
                tool_id,
                canonical_args_hash,
                idempotency_key,
            )
            return self._row_to_dict(row)

    def record_tool_call(
        self,
        call_id: str | None = None,
        task_id: str = "",
        tool_name: str = "",
        risk_class: str = "R1",
        args: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        """Convenience method for recording / beginning a tool call."""
        cid = call_id or f"cal_{uuid.uuid4().hex[:12]}"
        now = utcnow_iso()
        attempt_id = kwargs.get("attempt_id", "att_1")
        step_id = kwargs.get("step_id", "stp_1")
        seq = kwargs.get("sequence_in_step", 1)
        args_dict = args or {}
        policy_decision = kwargs.get("policy_decision", "ALLOW")
        idempotency_key = kwargs.get("idempotency_key", f"idem_{cid}")
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO tool_calls (
                    call_id, task_id, attempt_id, step_id, sequence_in_step,
                    tool_id, risk_class, canonical_args_hash, arguments_redacted_json,
                    replayed_from_call_id, policy_decision, idempotency_key,
                    started_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'PENDING')
                """,
                (
                    cid,
                    task_id,
                    attempt_id,
                    step_id,
                    seq,
                    tool_name,
                    risk_class,
                    sha256_hex(canonical_json(args_dict)),
                    canonical_json(args_dict),
                    policy_decision,
                    idempotency_key,
                    now,
                ),
            )
            self.conn.commit()
            return cid

    def begin_tool_call(
        self,
        *,
        task_id: str,
        attempt_id: str,
        step_id: str,
        sequence_in_step: int,
        tool_id: str,
        risk_class: str,
        canonical_args_hash: str,
        arguments_redacted: dict[str, Any],
        policy_decision: str,
        idempotency_key: str,
        replayed_from_call_id: str | None = None,
        fencing_token: int | None = None,
    ) -> str:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.begin_tool_call_async,
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                sequence_in_step=sequence_in_step,
                tool_id=tool_id,
                risk_class=risk_class,
                canonical_args_hash=canonical_args_hash,
                arguments_redacted=arguments_redacted,
                policy_decision=policy_decision,
                idempotency_key=idempotency_key,
                replayed_from_call_id=replayed_from_call_id,
                fencing_token=fencing_token,
            )
        with self._lock:
            if fencing_token is not None:
                max_tok_row = self.conn.execute(
                    "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                if fencing_token < max_tok:
                    raise ConcurrencyFenceError(
                        f"Stale fencing token {fencing_token} < active token {max_tok} for task {task_id}"
                    )
            call_id = f"cal_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            self.conn.execute(
                """
                INSERT INTO tool_calls (
                    call_id, task_id, attempt_id, step_id, sequence_in_step,
                    tool_id, risk_class, canonical_args_hash, arguments_redacted_json,
                    replayed_from_call_id, policy_decision, idempotency_key,
                    started_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
                """,
                (
                    call_id,
                    task_id,
                    attempt_id,
                    step_id,
                    sequence_in_step,
                    tool_id,
                    risk_class,
                    canonical_args_hash,
                    canonical_json(arguments_redacted),
                    replayed_from_call_id,
                    policy_decision,
                    idempotency_key,
                    now,
                ),
            )
            self.conn.commit()
            return call_id

    async def begin_tool_call_async(
        self,
        *,
        task_id: str,
        attempt_id: str,
        step_id: str,
        sequence_in_step: int,
        tool_id: str,
        risk_class: str,
        canonical_args_hash: str,
        arguments_redacted: dict[str, Any],
        policy_decision: str,
        idempotency_key: str,
        replayed_from_call_id: str | None = None,
        fencing_token: int | None = None,
    ) -> str:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.begin_tool_call,
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                sequence_in_step=sequence_in_step,
                tool_id=tool_id,
                risk_class=risk_class,
                canonical_args_hash=canonical_args_hash,
                arguments_redacted=arguments_redacted,
                policy_decision=policy_decision,
                idempotency_key=idempotency_key,
                replayed_from_call_id=replayed_from_call_id,
                fencing_token=fencing_token,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            if fencing_token is not None:
                max_tok_row = await conn.fetchrow(
                    "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = $1",
                    task_id,
                )
                max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                if fencing_token < max_tok:
                    raise ConcurrencyFenceError(
                        f"Stale fencing token {fencing_token} < active token {max_tok} for task {task_id}"
                    )
            call_id = f"cal_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            await conn.execute(
                """
                INSERT INTO tool_calls (
                    call_id, task_id, attempt_id, step_id, sequence_in_step,
                    tool_id, risk_class, canonical_args_hash, arguments_redacted_json,
                    replayed_from_call_id, policy_decision, idempotency_key,
                    started_at, status
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 'PENDING')
                """,
                call_id,
                task_id,
                attempt_id,
                step_id,
                sequence_in_step,
                tool_id,
                risk_class,
                canonical_args_hash,
                canonical_json(arguments_redacted),
                replayed_from_call_id,
                policy_decision,
                idempotency_key,
                now,
            )
            return call_id

    def seal_tool_call(
        self,
        call_id: str,
        result: dict[str, Any],
        *,
        status: str = "SEALED",
        result_ref: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.seal_tool_call_async,
                call_id,
                result,
                status=status,
                result_ref=result_ref,
                fencing_token=fencing_token,
            )
        with self._lock:
            if fencing_token is not None:
                tc_row = self.conn.execute("SELECT task_id FROM tool_calls WHERE call_id = ?", (call_id,)).fetchone()
                if tc_row:
                    t_id = tc_row["task_id"]
                    max_tok_row = self.conn.execute(
                        "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = ?",
                        (t_id,),
                    ).fetchone()
                    max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                    if fencing_token < max_tok:
                        raise ConcurrencyFenceError(
                            f"Stale fencing token {fencing_token} < active token {max_tok} for task {t_id}"
                        )
            now = utcnow_iso()
            self.conn.execute(
                """
                UPDATE tool_calls
                SET result_json = ?, result_ref = ?, ended_at = ?, status = ?
                WHERE call_id = ?
                """,
                (canonical_json(result), result_ref, now, status, call_id),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM tool_calls WHERE call_id = ?", (call_id,)).fetchone()
            try:
                if row and row["task_id"]:
                    t_name = row["tool_id"] if "tool_id" in row.keys() else (row["tool_name"] if "tool_name" in row.keys() else "")
                    a_text = str(row["arguments_redacted_json"] if "arguments_redacted_json" in row.keys() else (row["args_json"] if "args_json" in row.keys() else ""))
                    self.search_index.append_tool_call(
                        task_id=row["task_id"],
                        tool_name=t_name,
                        args_text=a_text,
                        result_text=json.dumps(result) if isinstance(result, (dict, list)) else str(result),
                    )
            except Exception as exc:
                _logger.debug("Non-fatal storage error: %s", exc)
            return self._row_to_dict(row)  # type: ignore[return-value]

    async def seal_tool_call_async(
        self,
        call_id: str,
        result: dict[str, Any],
        *,
        status: str = "SEALED",
        result_ref: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.seal_tool_call,
                call_id,
                result,
                status=status,
                result_ref=result_ref,
                fencing_token=fencing_token,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            if fencing_token is not None:
                tc_row = await conn.fetchrow("SELECT task_id FROM tool_calls WHERE call_id = $1", call_id)
                if tc_row:
                    t_id = tc_row["task_id"]
                    max_tok_row = await conn.fetchrow(
                        "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = $1",
                        t_id,
                    )
                    max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                    if fencing_token < max_tok:
                        raise ConcurrencyFenceError(
                            f"Stale fencing token {fencing_token} < active token {max_tok} for task {t_id}"
                        )
            now = utcnow_iso()
            await conn.execute(
                """
                UPDATE tool_calls
                SET result_json = $1, result_ref = $2, ended_at = $3, status = $4
                WHERE call_id = $5
                """,
                canonical_json(result),
                result_ref,
                now,
                status,
                call_id,
            )
            row = await conn.fetchrow("SELECT * FROM tool_calls WHERE call_id = $1", call_id)
            try:
                if row and row["task_id"]:
                    t_name = row["tool_id"] if "tool_id" in row else (row["tool_name"] if "tool_name" in row else "")
                    a_text = str(row["arguments_redacted_json"] if "arguments_redacted_json" in row else (row["args_json"] if "args_json" in row else ""))
                    self.search_index.append_tool_call(
                        task_id=row["task_id"],
                        tool_name=t_name,
                        args_text=a_text,
                        result_text=json.dumps(result) if isinstance(result, (dict, list)) else str(result),
                    )
            except Exception as exc:
                _logger.debug("Non-fatal storage error: %s", exc)
            return self._row_to_dict(row)  # type: ignore[return-value]

    def list_tool_calls(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_tool_calls_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM tool_calls WHERE task_id = ? ORDER BY started_at ASC", (task_id,)
            ).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_tool_calls_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_tool_calls, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM tool_calls WHERE task_id = $1 ORDER BY started_at ASC", task_id
            )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    @staticmethod
    def _tool_result_page_bounds(offset: int, limit: int) -> tuple[int, int]:
        if type(offset) is not int or not 0 <= offset < 2**31 - 1:
            raise ValueError("offset must be an integer between 0 and 2147483646")
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit must be a positive integer")
        return offset, min(limit, 4096)

    @staticmethod
    def _tool_result_page(row: Any, offset: int) -> dict[str, Any]:
        if row is None:
            raise KeyError("Tool result not found for this task and call")
        content, total = row["content"], int(row["total_chars"])
        page: dict[str, Any] = {"content": content, "totalChars": total}
        next_offset = offset + len(content)
        if next_offset < total:
            page["nextOffset"] = next_offset
        return page

    def get_tool_result_page(
        self, task_id: str, call_id: str, offset: int = 0, limit: int = 4096
    ) -> dict[str, Any]:
        """Read raw stored JSON by character, without loading/parsing a result.

        Call and task must both match. result_ref is deliberately never opened.
        Session authorization belongs to the calling surface.
        """
        offset, limit = self._tool_result_page_bounds(offset, limit)
        if self.backend_type == "postgres":
            return self._run_sync(self.get_tool_result_page_async, task_id, call_id, offset, limit)
        with self._lock:
            row = self.conn.execute(
                "SELECT substr(result_json, ?, ?) AS content, length(result_json) AS total_chars "
                "FROM tool_calls WHERE task_id = ? AND call_id = ? AND result_json IS NOT NULL",
                (offset + 1, limit, task_id, call_id),
            ).fetchone()
        return self._tool_result_page(row, offset)

    async def get_tool_result_page_async(
        self, task_id: str, call_id: str, offset: int = 0, limit: int = 4096
    ) -> dict[str, Any]:
        offset, limit = self._tool_result_page_bounds(offset, limit)
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_tool_result_page, task_id, call_id, offset, limit)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT substr(result_json::text, $1::integer, $2::integer) AS content, "
                "length(result_json::text) AS total_chars FROM tool_calls "
                "WHERE task_id = $3 AND call_id = $4 AND result_json IS NOT NULL",
                offset + 1, limit, task_id, call_id,
            )
        return self._tool_result_page(row, offset)

    def get_call_journal(self, task_id: str) -> list[dict[str, Any]]:
        return self.list_tool_calls(task_id)

    async def get_call_journal_async(self, task_id: str) -> list[dict[str, Any]]:
        return await self.list_tool_calls_async(task_id)

    def record_artifact(
        self,
        *,
        task_id: str,
        kind: str,
        uri: str,
        sha256: str,
        size_bytes: int,
        media_type: str = "application/json",
        sensitivity: str = "internal",
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.record_artifact_async,
                task_id=task_id,
                kind=kind,
                uri=uri,
                sha256=sha256,
                size_bytes=size_bytes,
                media_type=media_type,
                sensitivity=sensitivity,
            )
        with self._lock:
            artifact_id = f"art_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            self.conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, task_id, kind, uri, sha256, size_bytes,
                    media_type, sensitivity, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (artifact_id, task_id, kind, uri, sha256, size_bytes, media_type, sensitivity, now),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            return self._row_to_dict(row)  # type: ignore[return-value]

    async def record_artifact_async(
        self,
        *,
        task_id: str,
        kind: str,
        uri: str,
        sha256: str,
        size_bytes: int,
        media_type: str = "application/json",
        sensitivity: str = "internal",
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.record_artifact,
                task_id=task_id,
                kind=kind,
                uri=uri,
                sha256=sha256,
                size_bytes=size_bytes,
                media_type=media_type,
                sensitivity=sensitivity,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            artifact_id = f"art_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            await conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, task_id, kind, uri, sha256, size_bytes,
                    media_type, sensitivity, created_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                artifact_id,
                task_id,
                kind,
                uri,
                sha256,
                size_bytes,
                media_type,
                sensitivity,
                now,
            )
            row = await conn.fetchrow("SELECT * FROM artifacts WHERE artifact_id = $1", artifact_id)
            return self._row_to_dict(row)  # type: ignore[return-value]

    def list_artifacts(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_artifacts_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
            ).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_artifacts_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_artifacts, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM artifacts WHERE task_id = $1 ORDER BY created_at ASC", task_id
            )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_artifact_async, artifact_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
            return self._row_to_dict(row)

    async def get_artifact_async(self, artifact_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_artifact, artifact_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM artifacts WHERE artifact_id = $1", artifact_id
            )
            return self._row_to_dict(row)

    def save_proof_bundle(
        self,
        *,
        task_id: str,
        attempt_id: str,
        git_diff_sha: str,
        git_diff_text: str,
        workspace_tree_sha: str,
        runtime_digest: str,
        ast_impact: dict[str, Any],
        verification_results: dict[str, Any],
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.save_proof_bundle_async,
                task_id=task_id,
                attempt_id=attempt_id,
                git_diff_sha=git_diff_sha,
                git_diff_text=git_diff_text,
                workspace_tree_sha=workspace_tree_sha,
                runtime_digest=runtime_digest,
                ast_impact=ast_impact,
                verification_results=verification_results,
            )
        with self._lock:
            proof_id = f"prf_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            events = self.list_events(task_id)
            tip_event_sha = events[-1]["event_sha256"] if events else ("0" * 64)
            signature_material = (
                f"{task_id}|{attempt_id}|{git_diff_sha}|{workspace_tree_sha}|"
                f"{runtime_digest}|{canonical_json(ast_impact)}|"
                f"{canonical_json(verification_results)}|{tip_event_sha}"
            )
            ledger_signature = f"integrity-sha256:{sha256_hex(signature_material)}"

            self.conn.execute(
                """
                INSERT INTO proof_bundles (
                    proof_id, task_id, attempt_id, git_diff_sha, git_diff_text,
                    workspace_tree_sha, runtime_digest, ast_impact_json,
                    verification_results_json, ledger_signature, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proof_id,
                    task_id,
                    attempt_id,
                    git_diff_sha,
                    git_diff_text,
                    workspace_tree_sha,
                    runtime_digest,
                    canonical_json(ast_impact),
                    canonical_json(verification_results),
                    ledger_signature,
                    now,
                ),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM proof_bundles WHERE proof_id = ?", (proof_id,)
            ).fetchone()
            return self._row_to_dict(row)  # type: ignore[return-value]

    async def save_proof_bundle_async(
        self,
        *,
        task_id: str,
        attempt_id: str,
        git_diff_sha: str,
        git_diff_text: str,
        workspace_tree_sha: str,
        runtime_digest: str,
        ast_impact: dict[str, Any],
        verification_results: dict[str, Any],
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.save_proof_bundle,
                task_id=task_id,
                attempt_id=attempt_id,
                git_diff_sha=git_diff_sha,
                git_diff_text=git_diff_text,
                workspace_tree_sha=workspace_tree_sha,
                runtime_digest=runtime_digest,
                ast_impact=ast_impact,
                verification_results=verification_results,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            proof_id = f"prf_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            rows = await conn.fetch(
                "SELECT * FROM task_events WHERE task_id = $1 ORDER BY sequence_no ASC", task_id
            )
            events = [self._row_to_dict(r) for r in rows if r is not None]
            tip_event_sha = events[-1]["event_sha256"] if events else ("0" * 64)
            signature_material = (
                f"{task_id}|{attempt_id}|{git_diff_sha}|{workspace_tree_sha}|"
                f"{runtime_digest}|{canonical_json(ast_impact)}|"
                f"{canonical_json(verification_results)}|{tip_event_sha}"
            )
            ledger_signature = f"integrity-sha256:{sha256_hex(signature_material)}"

            await conn.execute(
                """
                INSERT INTO proof_bundles (
                    proof_id, task_id, attempt_id, git_diff_sha, git_diff_text,
                    workspace_tree_sha, runtime_digest, ast_impact_json,
                    verification_results_json, ledger_signature, created_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """,
                proof_id,
                task_id,
                attempt_id,
                git_diff_sha,
                git_diff_text,
                workspace_tree_sha,
                runtime_digest,
                canonical_json(ast_impact),
                canonical_json(verification_results),
                ledger_signature,
                now,
            )
            row = await conn.fetchrow("SELECT * FROM proof_bundles WHERE proof_id = $1", proof_id)
            return self._row_to_dict(row)  # type: ignore[return-value]

    def save_signed_proof(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Import an exact peer-signed proof idempotently without regenerating its identity."""
        from harness_core.capabilities.proof import SignedProofArtifact

        signed = SignedProofArtifact.from_dict(payload)
        if self.backend_type == "postgres":
            return self._run_sync(self.save_signed_proof_async, signed.to_dict())
        proof = signed.proof
        values = (
            proof["proof_id"], proof["task_id"], proof["attempt_id"],
            proof["git_diff_sha"], proof["git_diff_text"], proof["workspace_tree_sha"],
            proof["runtime_digest"], canonical_json(proof["ast_impact"]),
            canonical_json(proof["verification_results"]), signed.signature,
            proof["created_at"], canonical_json(signed.to_dict()),
        )
        with self._lock:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO proof_bundles (
                        proof_id, task_id, attempt_id, git_diff_sha, git_diff_text,
                        workspace_tree_sha, runtime_digest, ast_impact_json,
                        verification_results_json, ledger_signature, created_at,
                        signed_proof_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(proof_id) DO NOTHING
                    """,
                    values,
                )
                row = self.conn.execute(
                    "SELECT * FROM proof_bundles WHERE proof_id = ?", (proof["proof_id"],)
                ).fetchone()
            current = self._row_to_dict(row)
            assert current is not None
            current.pop("signed_proof", None)
            current.pop("ast_impact_json", None)
            current.pop("verification_results_json", None)
            expected = {
                **proof,
                "ledger_signature": signed.signature,
                "signed_proof_json": canonical_json(signed.to_dict()),
            }
            if current != expected:
                raise ValueError("Conflicting data uses an existing signed proof id.")
            return current

    async def save_signed_proof_async(self, payload: dict[str, Any]) -> dict[str, Any]:
        from harness_core.capabilities.proof import SignedProofArtifact

        signed = SignedProofArtifact.from_dict(payload)
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.save_signed_proof, signed.to_dict())
        proof = signed.proof
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO proof_bundles (
                        proof_id, task_id, attempt_id, git_diff_sha, git_diff_text,
                        workspace_tree_sha, runtime_digest, ast_impact_json,
                        verification_results_json, ledger_signature, created_at,
                        signed_proof_json
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                    ON CONFLICT (proof_id) DO NOTHING
                    """,
                    proof["proof_id"], proof["task_id"], proof["attempt_id"],
                    proof["git_diff_sha"], proof["git_diff_text"], proof["workspace_tree_sha"],
                    proof["runtime_digest"], canonical_json(proof["ast_impact"]),
                    canonical_json(proof["verification_results"]), signed.signature,
                    proof["created_at"], canonical_json(signed.to_dict()),
                )
                row = await conn.fetchrow(
                    "SELECT * FROM proof_bundles WHERE proof_id = $1", (proof["proof_id"],)
                )
        current = self._row_to_dict(row)
        assert current is not None
        current.pop("signed_proof", None)
        expected = {
            **proof,
            "ledger_signature": signed.signature,
            "signed_proof_json": canonical_json(signed.to_dict()),
        }
        if current != expected:
            raise ValueError("Conflicting data uses an existing signed proof id.")
        return current

    def attach_signed_proof(self, proof_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        from harness_core.capabilities.proof import SignedProofArtifact

        signed = SignedProofArtifact.from_dict(payload)
        if self.backend_type == "postgres":
            return self._run_sync(self.attach_signed_proof_async, proof_id, signed.to_dict())
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM proof_bundles WHERE proof_id = ?", (proof_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Proof bundle not found: {proof_id}")
            current = self._row_to_dict(row)
            assert current is not None
            for name in ("ast_impact", "verification_results"):
                current.pop(f"{name}_json", None)
            current.pop("signed_proof_json", None)
            current.pop("signed_proof", None)
            immutable_proof = {
                key: value for key, value in signed.proof.items() if key != "ledger_signature"
            }
            current.pop("ledger_signature", None)
            if current != immutable_proof:
                raise ValueError("Signed proof does not match the stored proof artifact.")
            self.conn.execute(
                "UPDATE proof_bundles SET ledger_signature = ?, signed_proof_json = ? WHERE proof_id = ?",
                (signed.signature, canonical_json(signed.to_dict()), proof_id),
            )
            self.conn.commit()
            updated = self.conn.execute(
                "SELECT * FROM proof_bundles WHERE proof_id = ?", (proof_id,)
            ).fetchone()
            return self._row_to_dict(updated)  # type: ignore[return-value]

    async def attach_signed_proof_async(
        self, proof_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        from harness_core.capabilities.proof import SignedProofArtifact

        signed = SignedProofArtifact.from_dict(payload)
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.attach_signed_proof, proof_id, signed.to_dict())
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM proof_bundles WHERE proof_id = $1", proof_id
                )
                if row is None:
                    raise KeyError(f"Proof bundle not found: {proof_id}")
                current = self._row_to_dict(row)
                assert current is not None
                for name in ("ast_impact", "verification_results"):
                    current.pop(f"{name}_json", None)
                current.pop("signed_proof_json", None)
                current.pop("signed_proof", None)
                immutable_proof = {
                    key: value for key, value in signed.proof.items() if key != "ledger_signature"
                }
                current.pop("ledger_signature", None)
                if current != immutable_proof:
                    raise ValueError("Signed proof does not match the stored proof artifact.")
                await conn.execute(
                    "UPDATE proof_bundles SET ledger_signature = $1, signed_proof_json = $2 "
                    "WHERE proof_id = $3",
                    signed.signature, canonical_json(signed.to_dict()), proof_id,
                )
                updated = await conn.fetchrow(
                    "SELECT * FROM proof_bundles WHERE proof_id = $1", proof_id
                )
                return self._row_to_dict(updated)  # type: ignore[return-value]

    def get_proof_bundle(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_proof_bundle_async, task_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM proof_bundles WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return self._row_to_dict(row)

    async def get_proof_bundle_async(self, task_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_proof_bundle, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM proof_bundles WHERE task_id = $1 ORDER BY created_at DESC LIMIT 1",
                task_id,
            )
            return self._row_to_dict(row)

    def search_tasks(
        self,
        query: str,
        project_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search tasks, execution transcripts, and logs via FTS5 BM25 index."""
        results = self.search_index.search(query, project_id=project_id, limit=limit)
        return [r.to_dict() for r in results]
