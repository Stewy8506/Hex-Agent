"""LedgerStore mixin for approvals, dialogue turns, compaction checkpoints, rewind, and leases."""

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


class LedgerDialogueMixin:

    def create_approval(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        step_id: str | None,
        action_type: str,
        action_params: dict[str, Any],
        blast_radius_summary: str,
        requested_by: str = "worker",
        risk_class: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.create_approval_async,
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                action_type=action_type,
                action_params=action_params,
                blast_radius_summary=blast_radius_summary,
                requested_by=requested_by,
                risk_class=risk_class,
                **extra,
            )
        with self._lock:
            approval_id = f"apr_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            action_hash = sha256_hex(f"{task_id}|{action_type}|{canonical_json(action_params)}")
            self.conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, task_id, attempt_id, step_id, action_type,
                    action_hash, action_params_json, blast_radius_summary,
                    requested_by, decision, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    approval_id,
                    task_id,
                    attempt_id,
                    step_id,
                    action_type,
                    action_hash,
                    canonical_json(action_params),
                    blast_radius_summary,
                    requested_by,
                    now,
                ),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            d = self._row_to_dict(row)  # type: ignore[return-value]
            if d is not None:
                if risk_class:
                    d["risk_class"] = risk_class
                elif "risk_class" in extra:
                    d["risk_class"] = extra["risk_class"]
            return d

    async def create_approval_async(
        self,
        *,
        task_id: str,
        attempt_id: str | None,
        step_id: str | None,
        action_type: str,
        action_params: dict[str, Any],
        blast_radius_summary: str,
        requested_by: str = "worker",
        risk_class: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.create_approval,
                task_id=task_id,
                attempt_id=attempt_id,
                step_id=step_id,
                action_type=action_type,
                action_params=action_params,
                blast_radius_summary=blast_radius_summary,
                requested_by=requested_by,
                risk_class=risk_class,
                **extra,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            approval_id = f"apr_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            action_hash = sha256_hex(f"{task_id}|{action_type}|{canonical_json(action_params)}")
            await conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, task_id, attempt_id, step_id, action_type,
                    action_hash, action_params_json, blast_radius_summary,
                    requested_by, decision, created_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'PENDING', $10)
                """,
                approval_id,
                task_id,
                attempt_id,
                step_id,
                action_type,
                action_hash,
                canonical_json(action_params),
                blast_radius_summary,
                requested_by,
                now,
            )
            row = await conn.fetchrow("SELECT * FROM approvals WHERE approval_id = $1", approval_id)
            d = self._row_to_dict(row)  # type: ignore[return-value]
            if d is not None:
                if risk_class:
                    d["risk_class"] = risk_class
                elif "risk_class" in extra:
                    d["risk_class"] = extra["risk_class"]
            return d

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_approval_async, approval_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return self._row_to_dict(row)

    async def get_approval_async(self, approval_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_approval, approval_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM approvals WHERE approval_id = $1", approval_id)
            return self._row_to_dict(row)

    def decide_approval(
        self,
        approval_id: str,
        decision: str,
        decided_by: str = "owner",
        comment: str = "",
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.decide_approval_async,
                approval_id,
                decision,
                decided_by=decided_by,
                comment=comment,
            )
        norm = decision.upper()
        if norm not in ("APPROVED", "REJECTED"):
            raise ValueError("Decision must be APPROVED or REJECTED")
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Approval not found: {approval_id}")
            now = utcnow_iso()
            self.conn.execute(
                """
                UPDATE approvals
                SET decision = ?, decided_by = ?, decided_at = ?, comment = ?
                WHERE approval_id = ?
                """,
                (norm, decided_by, now, comment, approval_id),
            )
            self._append_event_locked(
                task_id=row["task_id"],
                attempt_id=row["attempt_id"],
                event_type=f"APPROVAL_{norm}",
                prior_state=None,
                next_state=None,
                reason_code=f"OWNER_{norm}",
                workspace_tree_sha=None,
                policy_version="pol-v1.3",
                payload={"approval_id": approval_id, "decision": norm, "comment": comment},
                actor=decided_by,
            )
            self.conn.commit()
            updated = self.conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return self._row_to_dict(updated)  # type: ignore[return-value]

    async def decide_approval_async(
        self,
        approval_id: str,
        decision: str,
        decided_by: str = "owner",
        comment: str = "",
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.decide_approval,
                approval_id,
                decision,
                decided_by=decided_by,
                comment=comment,
            )
        norm = decision.upper()
        if norm not in ("APPROVED", "REJECTED"):
            raise ValueError("Decision must be APPROVED or REJECTED")
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM approvals WHERE approval_id = $1", approval_id)
                if not row:
                    raise KeyError(f"Approval not found: {approval_id}")
                now = utcnow_iso()
                await conn.execute(
                    """
                    UPDATE approvals
                    SET decision = $1, decided_by = $2, decided_at = $3, comment = $4
                    WHERE approval_id = $5
                    """,
                    norm,
                    decided_by,
                    now,
                    comment,
                    approval_id,
                )
                await self._append_event_async_conn(
                    conn=conn,
                    task_id=row["task_id"],
                    attempt_id=row["attempt_id"],
                    event_type=f"APPROVAL_{norm}",
                    prior_state=None,
                    next_state=None,
                    reason_code=f"OWNER_{norm}",
                    workspace_tree_sha=None,
                    policy_version="pol-v1.3",
                    payload={"approval_id": approval_id, "decision": norm, "comment": comment},
                    actor=decided_by,
                )
                updated = await conn.fetchrow("SELECT * FROM approvals WHERE approval_id = $1", approval_id)
                return self._row_to_dict(updated)  # type: ignore[return-value]

    def list_approvals(self, task_id: str | None = None, decision: str | None = None) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_approvals_async, task_id=task_id, decision=decision)
        with self._lock:
            query = "SELECT * FROM approvals WHERE 1=1"
            params: list[Any] = []
            if task_id:
                query += " AND task_id = ?"
                params.append(task_id)
            if decision:
                query += " AND decision = ?"
                params.append(decision.upper())
            query += " ORDER BY created_at DESC"
            rows = self.conn.execute(query, tuple(params)).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_approvals_async(self, task_id: str | None = None, decision: str | None = None) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_approvals, task_id=task_id, decision=decision)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            query = "SELECT * FROM approvals WHERE 1=1"
            params: list[Any] = []
            if task_id:
                params.append(task_id)
                query += f" AND task_id = ${len(params)}"
            if decision:
                params.append(decision.upper())
                query += f" AND decision = ${len(params)}"
            query += " ORDER BY created_at DESC"
            rows = await conn.fetch(query, *params)
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def ensure_task_exists(self, task_id: str, goal: str = "") -> None:
        """Ensure task row exists in tasks table to satisfy foreign keys."""
        if self.backend_type == "postgres":
            return self._run_sync(self.ensure_task_exists_async, task_id, goal)
        with self._lock:
            row = self.conn.execute("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                now = utcnow_iso()
                self.conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, goal, execution_mode, status, priority,
                        budget_json, constraints_json, policy_snapshot_id, version,
                        created_at, updated_at
                    ) VALUES (?, ?, 'standard', 'RUNNING', 50, '{}', '{}', 'pol-v1.3', 1, ?, ?)
                    """,
                    (task_id, goal or f"Session task {task_id}", now, now),
                )
                self.conn.commit()

    async def ensure_task_exists_async(self, task_id: str, goal: str = "") -> None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.ensure_task_exists, task_id, goal)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT task_id FROM tasks WHERE task_id = $1", task_id)
            if not row:
                now = utcnow_iso()
                await conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, goal, execution_mode, status, priority,
                        budget_json, constraints_json, policy_snapshot_id, version,
                        created_at, updated_at
                    ) VALUES ($1, $2, 'standard', 'RUNNING', 50, '{}', '{}', 'pol-v1.3', 1, $3, $4)
                    """,
                    task_id, goal or f"Session task {task_id}", now, now,
                )

    def record_dialogue_turn(
        self,
        task_id: str,
        turn_index: int,
        role: str,
        content: str,
        branch_id: str = "main",
        is_active: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an individual dialogue turn into the ledger."""
        if self.backend_type == "postgres":
            return self._run_sync(
                self.record_dialogue_turn_async,
                task_id, turn_index, role, content, branch_id, is_active, metadata
            )
        self.ensure_task_exists(task_id)
        with self._lock:
            turn_id = f"trn_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            meta_str = canonical_json(metadata or {})
            self.conn.execute(
                """
                INSERT INTO dialogue_turns (
                    turn_id, task_id, turn_index, role, content,
                    is_active, branch_id, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (turn_id, task_id, turn_index, role, content, 1 if is_active else 0, branch_id, meta_str, now),
            )
            self.conn.commit()
            return {
                "turn_id": turn_id,
                "task_id": task_id,
                "turn_index": turn_index,
                "role": role,
                "content": content,
                "is_active": is_active,
                "branch_id": branch_id,
                "metadata": metadata or {},
                "created_at": now,
            }

    async def record_dialogue_turn_async(
        self,
        task_id: str,
        turn_index: int,
        role: str,
        content: str,
        branch_id: str = "main",
        is_active: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.record_dialogue_turn, task_id, turn_index, role, content, branch_id, is_active, metadata
            )
        await self.ensure_task_exists_async(task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            turn_id = f"trn_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            meta_str = canonical_json(metadata or {})
            await conn.execute(
                """
                INSERT INTO dialogue_turns (
                    turn_id, task_id, turn_index, role, content,
                    is_active, branch_id, metadata_json, created_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                turn_id, task_id, turn_index, role, content, 1 if is_active else 0, branch_id, meta_str, now,
            )
            return {
                "turn_id": turn_id,
                "task_id": task_id,
                "turn_index": turn_index,
                "role": role,
                "content": content,
                "is_active": is_active,
                "branch_id": branch_id,
                "metadata": metadata or {},
                "created_at": now,
            }

    def save_dialogue_turns(
        self,
        task_id: str,
        messages: list[dict[str, Any]],
        branch_id: str = "main",
    ) -> list[dict[str, Any]]:
        """Batch persist a list of messages into dialogue_turns."""
        from harness_core.storage.timeline_rewind import group_messages_by_turn

        groups = group_messages_by_turn(messages)
        saved: list[dict[str, Any]] = []
        for t_idx, msgs in groups:
            for m in msgs:
                rec = self.record_dialogue_turn(
                    task_id=task_id,
                    turn_index=t_idx,
                    role=m.get("role", "user"),
                    content=str(m.get("content", "")),
                    branch_id=branch_id,
                    is_active=True,
                    metadata={"turn_id": m.get("turn_id") or m.get("id")},
                )
                saved.append(rec)
        return saved

    def get_active_dialogue(self, task_id: str) -> list[dict[str, Any]]:
        """Fetch all active dialogue turns for a task in chronological order."""
        if self.backend_type == "postgres":
            return self._run_sync(self.get_active_dialogue_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT turn_id, task_id, turn_index, role, content, is_active, branch_id, metadata_json, created_at
                FROM dialogue_turns
                WHERE task_id = ? AND is_active = 1
                ORDER BY turn_index ASC, created_at ASC
                """,
                (task_id,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    async def get_active_dialogue_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_active_dialogue, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT turn_id, task_id, turn_index, role, content, is_active, branch_id, metadata_json, created_at
                FROM dialogue_turns
                WHERE task_id = $1 AND is_active = 1
                ORDER BY turn_index ASC, created_at ASC
                """,
                task_id,
            )
            return [self._row_to_dict(r) for r in rows]

    def get_all_dialogue_turns(self, task_id: str) -> list[dict[str, Any]]:
        """Fetch all dialogue turns (including soft-branched/inactive turns) for a task."""
        if self.backend_type == "postgres":
            return self._run_sync(self.get_all_dialogue_turns_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT turn_id, task_id, turn_index, role, content, is_active, branch_id, metadata_json, created_at
                FROM dialogue_turns
                WHERE task_id = ?
                ORDER BY turn_index ASC, created_at ASC
                """,
                (task_id,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    async def get_all_dialogue_turns_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_all_dialogue_turns, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT turn_id, task_id, turn_index, role, content, is_active, branch_id, metadata_json, created_at
                FROM dialogue_turns
                WHERE task_id = $1
                ORDER BY turn_index ASC, created_at ASC
                """,
                task_id,
            )
            return [self._row_to_dict(r) for r in rows]

    def save_compaction_checkpoint(
        self,
        task_id: str,
        summary_text: str,
        cut_turn_index: int,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a compaction checkpoint: the summary + the cut boundary it covers.

        Stored as an active ``dialogue_turns`` row (role ``system``) tagged
        ``type=compaction_checkpoint`` so ``reconstruct_active_dialogue`` can rebuild
        the compacted window after a restart instead of replaying raw turns.
        Raw rows are left active for forensic/rewind completeness; the cut boundary
        alone decides what reconstruction skips.
        """
        previous = self.load_compaction_checkpoint(task_id)
        previous_meta = (previous or {}).get("metadata") or {}
        previous_cut = previous_meta.get("cut_turn_index")
        meta = {
            "type": "compaction_checkpoint",
            "cut_turn_index": int(cut_turn_index),
            "parent_checkpoint_id": (previous or {}).get("turn_id"),
            "covered_turn_range": [
                int(previous_cut) + 1 if previous_cut is not None else 0,
                int(cut_turn_index),
            ],
        }
        meta.update(metadata or {})
        row = self.record_dialogue_turn(
            task_id=task_id,
            turn_index=int(cut_turn_index),
            role="system",
            content=summary_text,
            metadata=meta,
        )
        try:
            self.record_event(
                task_id=task_id,
                event_type="CONTEXT_COMPACTED",
                reason_code="COMPACTION_CHECKPOINT_SAVED",
                payload={
                    "cut_turn_index": int(cut_turn_index),
                    "summary_chars": len(summary_text),
                    **{k: v for k, v in (metadata or {}).items() if k != "type"},
                },
            )
        except Exception as exc:
            _logger.debug("Non-fatal storage error: %s", exc)
        return row

    def load_compaction_checkpoint(self, task_id: str) -> dict[str, Any] | None:
        """Return the newest active compaction checkpoint row for a task, or None."""
        checkpoints = [
            r
            for r in self.get_active_dialogue(task_id)
            if (r.get("metadata") or {}).get("type") == "compaction_checkpoint"
        ]
        if not checkpoints:
            return None
        return max(
            checkpoints,
            key=lambda r: (int(r.get("turn_index") or 0), str(r.get("created_at") or "")),
        )

    def list_compaction_checkpoints(self, task_id: str) -> list[dict[str, Any]]:
        """Return the compaction checkpoint lineage for a task, oldest first."""
        checkpoints = [
            r
            for r in self.get_active_dialogue(task_id)
            if (r.get("metadata") or {}).get("type") == "compaction_checkpoint"
        ]
        return sorted(
            checkpoints,
            key=lambda r: (int(r.get("turn_index") or 0), str(r.get("created_at") or "")),
        )

    def reconstruct_active_dialogue(self, task_id: str) -> dict[str, Any]:
        """Rebuild the live conversation window from durable dialogue state.

        Without a checkpoint this is the full raw transcript; with one it is the
        checkpoint summary followed by every active row recorded after the cut
        boundary — the durable equivalent of the in-memory compacted window.
        """
        rows = [r for r in self.get_active_dialogue(task_id) if r.get("content")]
        checkpoint = self.load_compaction_checkpoint(task_id)
        def _row_msg(r: dict[str, Any]) -> dict[str, Any]:
            msg: dict[str, Any] = {
                "role": r["role"],
                "content": r["content"],
                "turn_index": r.get("turn_index"),
            }
            meta = r.get("metadata") or {}
            if isinstance(meta, dict):
                if meta.get("tool"):
                    msg["tool"] = meta["tool"]
                    msg["name"] = meta["tool"]
                if meta.get("call_id"):
                    msg["call_id"] = meta["call_id"]
            return msg

        if checkpoint is None:
            messages = [_row_msg(r) for r in rows]
            next_index = max((int(r.get("turn_index") or 0) for r in rows), default=-1) + 1
            return {"messages": messages, "next_turn_index": next_index, "checkpoint": None}

        cut = int((checkpoint.get("metadata") or {}).get("cut_turn_index", checkpoint.get("turn_index") or 0))
        messages: list[dict[str, Any]] = [{"role": checkpoint["role"], "content": checkpoint["content"]}]
        messages.extend(
            _row_msg(r)
            for r in rows
            if int(r.get("turn_index") or 0) > cut
            and (r.get("metadata") or {}).get("type") != "compaction_checkpoint"
        )
        next_index = max((int(r.get("turn_index") or 0) for r in rows), default=cut) + 1
        return {"messages": messages, "next_turn_index": next_index, "checkpoint": checkpoint}

    def revert_tool_calls_for_turns(self, task_id: str, turn_indices: list[int]) -> int:
        """Mark tool calls belonging to specified turn indices as REVERTED."""
        if not turn_indices:
            return 0
        step_ids = [f"turn_{idx}" for idx in turn_indices]
        if self.backend_type == "postgres":
            return self._run_sync(self.revert_tool_calls_for_turns_async, task_id, turn_indices)
        with self._lock:
            placeholders = ",".join(["?"] * len(step_ids))
            cur = self.conn.execute(
                f"""
                UPDATE tool_calls
                SET status = 'REVERTED'
                WHERE task_id = ? AND step_id IN ({placeholders}) AND status != 'REVERTED'
                """,
                [task_id, *step_ids],
            )
            self.conn.commit()
            return cur.rowcount

    async def revert_tool_calls_for_turns_async(self, task_id: str, turn_indices: list[int]) -> int:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.revert_tool_calls_for_turns, task_id, turn_indices)
        step_ids = [f"turn_{idx}" for idx in turn_indices]
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE tool_calls
                SET status = 'REVERTED'
                WHERE task_id = $1 AND step_id = ANY($2::text[]) AND status != 'REVERTED'
                """,
                task_id, step_ids,
            )
            try:
                return int(result.split()[-1])
            except Exception:
                return 0

    def record_timeline_branch(
        self,
        task_id: str,
        branch_id: str,
        superseded_turns: list[dict[str, Any]],
        reason: str = "",
    ) -> dict[str, Any]:
        """Archive superseded dialogue turns under a branch ID, revert corresponding tools,
        and record a cryptographically hash-chained TIMELINE_REWOUND event."""
        if self.backend_type == "postgres":
            return self._run_sync(self.record_timeline_branch_async, task_id, branch_id, superseded_turns, reason)

        self.ensure_task_exists(task_id)

        # 1. Soft-branch dialogue turns in ledger
        superseded_indices: set[int] = set()
        with self._lock:
            for t in superseded_turns:
                t_idx = t.get("turn_index") or t.get("turn")
                if t_idx is not None:
                    superseded_indices.add(int(t_idx))

                turn_id = t.get("turn_id") or t.get("id")
                if turn_id:
                    self.conn.execute(
                        "UPDATE dialogue_turns SET is_active = 0, branch_id = ? WHERE turn_id = ?",
                        (branch_id, turn_id),
                    )
                elif t_idx is not None:
                    self.conn.execute(
                        "UPDATE dialogue_turns SET is_active = 0, branch_id = ? WHERE task_id = ? AND turn_index = ?",
                        (branch_id, task_id, int(t_idx)),
                    )
                else:
                    # Insert as archived record
                    now = utcnow_iso()
                    new_tid = f"trn_{uuid.uuid4().hex[:12]}"
                    self.conn.execute(
                        """
                        INSERT INTO dialogue_turns (
                            turn_id, task_id, turn_index, role, content,
                            is_active, branch_id, metadata_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, 0, ?, '{}', ?)
                        """,
                        (new_tid, task_id, 0, t.get("role", "unknown"), str(t.get("content", "")), branch_id, now),
                    )
            self.conn.commit()

        # 2. Revert uncommitted/trailing tool executions
        reverted_count = self.revert_tool_calls_for_turns(task_id, sorted(superseded_indices))

        # 3. Hash-chained TIMELINE_REWOUND event
        ev = self.record_event(
            task_id=task_id,
            event_type="TIMELINE_REWOUND",
            reason_code="TIMELINE_REWIND",
            payload={
                "branch_id": branch_id,
                "reason": reason,
                "superseded_turn_count": len(superseded_turns),
                "superseded_turn_indices": sorted(superseded_indices),
                "reverted_tool_count": reverted_count,
            },
        )

        return {
            "branch_id": branch_id,
            "event_id": ev.get("event_id"),
            "reverted_tool_count": reverted_count,
            "superseded_count": len(superseded_turns),
        }

    async def record_timeline_branch_async(
        self,
        task_id: str,
        branch_id: str,
        superseded_turns: list[dict[str, Any]],
        reason: str = "",
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.record_timeline_branch, task_id, branch_id, superseded_turns, reason)

        await self.ensure_task_exists_async(task_id)
        superseded_indices: set[int] = set()
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            for t in superseded_turns:
                t_idx = t.get("turn_index") or t.get("turn")
                if t_idx is not None:
                    superseded_indices.add(int(t_idx))

                turn_id = t.get("turn_id") or t.get("id")
                if turn_id:
                    await conn.execute(
                        "UPDATE dialogue_turns SET is_active = 0, branch_id = $1 WHERE turn_id = $2",
                        branch_id, turn_id,
                    )
                elif t_idx is not None:
                    await conn.execute(
                        "UPDATE dialogue_turns SET is_active = 0, branch_id = $1 WHERE task_id = $2 AND turn_index = $3",
                        branch_id, task_id, int(t_idx),
                    )
                else:
                    now = utcnow_iso()
                    new_tid = f"trn_{uuid.uuid4().hex[:12]}"
                    await conn.execute(
                        """
                        INSERT INTO dialogue_turns (
                            turn_id, task_id, turn_index, role, content,
                            is_active, branch_id, metadata_json, created_at
                        ) VALUES ($1, $2, $3, $4, $5, 0, $6, '{}', $7)
                        """,
                        new_tid, task_id, 0, t.get("role", "unknown"), str(t.get("content", "")), branch_id, now,
                    )

        reverted_count = await self.revert_tool_calls_for_turns_async(task_id, sorted(superseded_indices))

        ev = await self.record_event_async(
            task_id=task_id,
            event_type="TIMELINE_REWOUND",
            reason_code="TIMELINE_REWIND",
            payload={
                "branch_id": branch_id,
                "reason": reason,
                "superseded_turn_count": len(superseded_turns),
                "superseded_turn_indices": sorted(superseded_indices),
                "reverted_tool_count": reverted_count,
            },
        )

        return {
            "branch_id": branch_id,
            "event_id": ev.get("event_id"),
            "reverted_tool_count": reverted_count,
            "superseded_count": len(superseded_turns),
        }

    def record_approval_lease(
        self,
        *,
        lease_id: str,
        command_prefix: str | None = None,
        allowed_paths: list[str] | None = None,
        scope: str = "temporal",
        ttl_seconds: int = 900,
        granted_at: float | None = None,
        expires_at: float | None = None,
        task_id: str | None = None,
        is_revoked: bool = False,
        bindings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.record_approval_lease_async,
                lease_id=lease_id,
                command_prefix=command_prefix,
                allowed_paths=allowed_paths,
                scope=scope,
                ttl_seconds=ttl_seconds,
                granted_at=granted_at,
                expires_at=expires_at,
                task_id=task_id,
                is_revoked=is_revoked,
                bindings=bindings,
            )
        now_f = time.time()
        g_at = granted_at if granted_at is not None else now_f
        exp_at = expires_at if expires_at is not None else (g_at + ttl_seconds)
        now_iso = utcnow_iso()
        paths = allowed_paths or []
        if task_id:
            try:
                self.ensure_task_exists(task_id)
            except Exception as exc:
                _logger.debug("Non-fatal storage error: %s", exc)
        with self._lock:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO approval_leases (
                    lease_id, task_id, command_prefix, allowed_paths_json,
                    scope, ttl_seconds, granted_at, expires_at, is_revoked, created_at,
                    bindings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lease_id,
                    task_id,
                    command_prefix,
                    canonical_json(paths),
                    scope,
                    ttl_seconds,
                    g_at,
                    exp_at,
                    1 if is_revoked else 0,
                    now_iso,
                    canonical_json(bindings or {}),
                ),
            )
            self.conn.commit()
            if task_id:
                try:
                    self.record_event(
                        task_id=task_id,
                        event_type="APPROVAL_LEASE_GRANTED",
                        payload={"lease_id": lease_id, "command_prefix": command_prefix, "expires_at": exp_at},
                    )
                except Exception as exc:
                    _logger.debug("Non-fatal storage error: %s", exc)
            row = self.conn.execute(
                "SELECT * FROM approval_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            d = self._row_to_dict(row)
            if d and "allowed_paths" not in d and "allowed_paths_json" in d:
                d["allowed_paths"] = json.loads(d["allowed_paths_json"]) if isinstance(d["allowed_paths_json"], str) else d["allowed_paths_json"]
            return d or {}

    async def record_approval_lease_async(
        self,
        *,
        lease_id: str,
        command_prefix: str | None = None,
        allowed_paths: list[str] | None = None,
        scope: str = "temporal",
        ttl_seconds: int = 900,
        granted_at: float | None = None,
        expires_at: float | None = None,
        task_id: str | None = None,
        is_revoked: bool = False,
        bindings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.record_approval_lease,
                lease_id=lease_id,
                command_prefix=command_prefix,
                allowed_paths=allowed_paths,
                scope=scope,
                ttl_seconds=ttl_seconds,
                granted_at=granted_at,
                expires_at=expires_at,
                task_id=task_id,
                is_revoked=is_revoked,
                bindings=bindings,
            )
        now_f = time.time()
        g_at = granted_at if granted_at is not None else now_f
        exp_at = expires_at if expires_at is not None else (g_at + ttl_seconds)
        now_iso = utcnow_iso()
        paths = allowed_paths or []
        if task_id:
            try:
                await self.ensure_task_exists_async(task_id)
            except Exception as exc:
                _logger.debug("Non-fatal storage error: %s", exc)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO approval_leases (
                    lease_id, task_id, command_prefix, allowed_paths_json,
                    scope, ttl_seconds, granted_at, expires_at, is_revoked, created_at,
                    bindings_json
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (lease_id) DO UPDATE SET
                    is_revoked = EXCLUDED.is_revoked,
                    expires_at = EXCLUDED.expires_at
                """,
                lease_id, task_id, command_prefix, canonical_json(paths),
                scope, ttl_seconds, g_at, exp_at, 1 if is_revoked else 0, now_iso,
                canonical_json(bindings or {}),
            )
            if task_id:
                try:
                    await self.record_event_async(
                        task_id=task_id,
                        event_type="APPROVAL_LEASE_GRANTED",
                        payload={"lease_id": lease_id, "command_prefix": command_prefix, "expires_at": exp_at},
                    )
                except Exception as exc:
                    _logger.debug("Non-fatal storage error: %s", exc)
            return {
                "lease_id": lease_id,
                "task_id": task_id,
                "command_prefix": command_prefix,
                "allowed_paths": paths,
                "scope": scope,
                "ttl_seconds": ttl_seconds,
                "granted_at": g_at,
                "expires_at": exp_at,
                "is_revoked": is_revoked,
                "created_at": now_iso,
                "bindings_json": canonical_json(bindings or {}),
            }

    def revoke_approval_lease(self, lease_id: str) -> bool:
        if self.backend_type == "postgres":
            return self._run_sync(self.revoke_approval_lease_async, lease_id)
        with self._lock:
            cur = self.conn.execute(
                "UPDATE approval_leases SET is_revoked = 1 WHERE lease_id = ?",
                (lease_id,),
            )
            self.conn.commit()
            return cur.rowcount > 0

    async def revoke_approval_lease_async(self, lease_id: str) -> bool:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.revoke_approval_lease, lease_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE approval_leases SET is_revoked = 1 WHERE lease_id = $1",
                lease_id,
            )
            return "UPDATE 1" in res

    def list_approval_leases(self, task_id: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_approval_leases_async, task_id, active_only)
        now_f = time.time()
        with self._lock:
            query = "SELECT * FROM approval_leases WHERE 1=1"
            params: list[Any] = []
            if task_id:
                query += " AND task_id = ?"
                params.append(task_id)
            if active_only:
                query += " AND is_revoked = 0 AND expires_at > ?"
                params.append(now_f)
            query += " ORDER BY granted_at DESC"
            rows = self.conn.execute(query, tuple(params)).fetchall()
            results = []
            for r in rows:
                d = self._row_to_dict(r)
                if d:
                    if "allowed_paths" not in d and "allowed_paths_json" in d:
                        try:
                            d["allowed_paths"] = json.loads(d["allowed_paths_json"]) if isinstance(d["allowed_paths_json"], str) else d["allowed_paths_json"]
                        except Exception:
                            d["allowed_paths"] = []
                    results.append(d)
            return results

    async def list_approval_leases_async(self, task_id: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_approval_leases, task_id, active_only)
        now_f = time.time()
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            query = "SELECT * FROM approval_leases WHERE 1=1"
            params: list[Any] = []
            param_idx = 1
            if task_id:
                query += f" AND task_id = ${param_idx}"
                params.append(task_id)
                param_idx += 1
            if active_only:
                query += f" AND is_revoked = 0 AND expires_at > ${param_idx}"
                params.append(now_f)
                param_idx += 1
            query += " ORDER BY granted_at DESC"
            rows = await conn.fetch(query, *params)
            results = []
            for r in rows:
                d = dict(r)
                if "allowed_paths_json" in d:
                    try:
                        d["allowed_paths"] = json.loads(d["allowed_paths_json"]) if isinstance(d["allowed_paths_json"], str) else d["allowed_paths_json"]
                    except Exception:
                        d["allowed_paths"] = []
                results.append(d)
            return results

    def cleanup_expired_approval_leases(self) -> int:
        if self.backend_type == "postgres":
            return self._run_sync(self.cleanup_expired_approval_leases_async)
        now_f = time.time()
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM approval_leases WHERE expires_at <= ? OR is_revoked = 1",
                (now_f,),
            )
            self.conn.commit()
            return cur.rowcount

    async def cleanup_expired_approval_leases_async(self) -> int:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.cleanup_expired_approval_leases)
        now_f = time.time()
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM approval_leases WHERE expires_at <= $1 OR is_revoked = 1",
                now_f,
            )
            # res is e.g. "DELETE 3"
            try:
                return int(res.split()[-1])
            except Exception:
                return 0
