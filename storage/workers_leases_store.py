"""LedgerStore mixin for workers, extensions, skills, attempts, and task leases."""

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


class LedgerWorkersLeasesMixin:

    def register_worker(
        self,
        worker_id: str,
        machine_class: str = "m4_air",
        cow_backend: str = "apfs_clone",
        capabilities: dict[str, Any] | None = None,
        local_llm_models: list[str] | None = None,
        trust_level: str = "trusted_local",
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.register_worker_async,
                worker_id,
                machine_class=machine_class,
                cow_backend=cow_backend,
                capabilities=capabilities,
                local_llm_models=local_llm_models,
                trust_level=trust_level,
            )
        with self._lock:
            now = utcnow_iso()
            self.conn.execute(
                """
                INSERT INTO workers (
                    worker_id, machine_class, capabilities_json, cow_backend,
                    local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'HEALTHY', ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    machine_class=excluded.machine_class,
                    capabilities_json=excluded.capabilities_json,
                    cow_backend=excluded.cow_backend,
                    local_llm_models_json=excluded.local_llm_models_json,
                    health='HEALTHY',
                    last_heartbeat_at=excluded.last_heartbeat_at
                """,
                (
                    worker_id,
                    machine_class,
                    canonical_json(capabilities or {}),
                    cow_backend,
                    canonical_json(local_llm_models or []),
                    trust_level,
                    now,
                    now,
                ),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            return self._row_to_dict(row)  # type: ignore[return-value]

    async def register_worker_async(
        self,
        worker_id: str,
        machine_class: str = "m4_air",
        cow_backend: str = "apfs_clone",
        capabilities: dict[str, Any] | None = None,
        local_llm_models: list[str] | None = None,
        trust_level: str = "trusted_local",
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.register_worker,
                worker_id,
                machine_class=machine_class,
                cow_backend=cow_backend,
                capabilities=capabilities,
                local_llm_models=local_llm_models,
                trust_level=trust_level,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            now = utcnow_iso()
            await conn.execute(
                """
                INSERT INTO workers (
                    worker_id, machine_class, capabilities_json, cow_backend,
                    local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                ) VALUES ($1, $2, $3, $4, $5, $6, 'HEALTHY', $7, $8)
                ON CONFLICT(worker_id) DO UPDATE SET
                    machine_class=excluded.machine_class,
                    capabilities_json=excluded.capabilities_json,
                    cow_backend=excluded.cow_backend,
                    local_llm_models_json=excluded.local_llm_models_json,
                    health='HEALTHY',
                    last_heartbeat_at=excluded.last_heartbeat_at
                """,
                worker_id,
                machine_class,
                canonical_json(capabilities or {}),
                cow_backend,
                canonical_json(local_llm_models or []),
                trust_level,
                now,
                now,
            )
            row = await conn.fetchrow("SELECT * FROM workers WHERE worker_id = $1", worker_id)
            return self._row_to_dict(row)  # type: ignore[return-value]

    def list_workers(self) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_workers_async)
        with self._lock:
            rows = self.conn.execute("SELECT * FROM workers ORDER BY registered_at ASC").fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_workers_async(self) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_workers)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM workers ORDER BY registered_at ASC")
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_worker(self, worker_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_worker_async, worker_id)
        with self._lock:
            row = self.conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            return self._row_to_dict(row)

    async def get_worker_async(self, worker_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_worker, worker_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM workers WHERE worker_id = $1", worker_id)
            return self._row_to_dict(row)

    def heartbeat_worker(self, worker_id: str, health: str = "HEALTHY") -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(self.heartbeat_worker_async, worker_id, health=health)
        with self._lock:
            now = utcnow_iso()
            self.conn.execute(
                """
                INSERT INTO workers (
                    worker_id, machine_class, capabilities_json, cow_backend,
                    local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                ) VALUES (?, 'worker', '{}', 'apfs_clone', '[]', 'trusted_local', ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    health=excluded.health,
                    last_heartbeat_at=excluded.last_heartbeat_at
                """,
                (worker_id, health, now, now),
            )
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
            return self._row_to_dict(row)  # type: ignore[return-value]

    async def heartbeat_worker_async(self, worker_id: str, health: str = "HEALTHY") -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.heartbeat_worker, worker_id, health=health)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            now = utcnow_iso()
            await conn.execute(
                """
                INSERT INTO workers (
                    worker_id, machine_class, capabilities_json, cow_backend,
                    local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                ) VALUES ($1, 'worker', '{}', 'apfs_clone', '[]', 'trusted_local', $2, $3, $4)
                ON CONFLICT(worker_id) DO UPDATE SET
                    health=excluded.health,
                    last_heartbeat_at=excluded.last_heartbeat_at
                """,
                worker_id,
                health,
                now,
                now,
            )
            row = await conn.fetchrow("SELECT * FROM workers WHERE worker_id = $1", worker_id)
            return self._row_to_dict(row)  # type: ignore[return-value]

    def upsert_extension(self, record: dict[str, Any]) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(self.upsert_extension_async, record)
        values = (
            record["extension_id"],
            record["version"],
            record["name"],
            record.get("description", ""),
            1 if record.get("enabled") else 0,
            record["status"],
            record.get("source_kind", "local"),
            record.get("source_ref", ""),
            record["manifest_sha256"],
            canonical_json(record["manifest"]),
            record["installed_at"],
            record["updated_at"],
        )
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO extensions (
                    extension_id, version, name, description, enabled, status,
                    source_kind, source_ref, manifest_sha256, manifest_json,
                    installed_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(extension_id) DO UPDATE SET
                    version=excluded.version,
                    name=excluded.name,
                    description=excluded.description,
                    enabled=excluded.enabled,
                    status=excluded.status,
                    source_kind=excluded.source_kind,
                    source_ref=excluded.source_ref,
                    manifest_sha256=excluded.manifest_sha256,
                    manifest_json=excluded.manifest_json,
                    installed_at=excluded.installed_at,
                    updated_at=excluded.updated_at
                """,
                values,
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM extensions WHERE extension_id = ?", (record["extension_id"],)
            ).fetchone()
            return self._extension_record(row)

    async def upsert_extension_async(self, record: dict[str, Any]) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.upsert_extension, record)
        values = (
            record["extension_id"], record["version"], record["name"],
            record.get("description", ""), int(bool(record.get("enabled"))), record["status"],
            record.get("source_kind", "local"), record.get("source_ref", ""),
            record["manifest_sha256"], canonical_json(record["manifest"]),
            record["installed_at"], record["updated_at"],
        )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO extensions (
                    extension_id, version, name, description, enabled, status,
                    source_kind, source_ref, manifest_sha256, manifest_json,
                    installed_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                ON CONFLICT(extension_id) DO UPDATE SET
                    version=excluded.version, name=excluded.name,
                    description=excluded.description, enabled=excluded.enabled,
                    status=excluded.status, source_kind=excluded.source_kind,
                    source_ref=excluded.source_ref, manifest_sha256=excluded.manifest_sha256,
                    manifest_json=excluded.manifest_json, installed_at=excluded.installed_at,
                    updated_at=excluded.updated_at
                """,
                *values,
            )
            row = await conn.fetchrow(
                "SELECT * FROM extensions WHERE extension_id = $1", (record["extension_id"],)
            )
            return self._extension_record(row)

    @staticmethod
    def _extension_record(row: Any) -> dict[str, Any]:
        if row is None:
            raise KeyError("Extension not found.")
        record = dict(row)
        record["enabled"] = bool(record.get("enabled"))
        try:
            record["manifest"] = json.loads(record.pop("manifest_json"))
        except (KeyError, json.JSONDecodeError, TypeError):
            record["manifest"] = {}
        return record

    def list_extensions(self) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_extensions_async)
        with self._lock:
            rows = self.conn.execute("SELECT * FROM extensions ORDER BY name ASC").fetchall()
            return [self._extension_record(row) for row in rows]

    async def list_extensions_async(self) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_extensions)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM extensions ORDER BY name ASC")
            return [self._extension_record(row) for row in rows]

    def get_extension(self, extension_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_extension_async, extension_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM extensions WHERE extension_id = ?", (extension_id,)
            ).fetchone()
            return self._extension_record(row) if row is not None else None

    async def get_extension_async(self, extension_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_extension, extension_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM extensions WHERE extension_id = $1", (extension_id,)
            )
            return self._extension_record(row) if row is not None else None

    def delete_extension(self, extension_id: str) -> bool:
        if self.backend_type == "postgres":
            return self._run_sync(self.delete_extension_async, extension_id)
        with self._lock:
            cursor = self.conn.execute("DELETE FROM extensions WHERE extension_id = ?", (extension_id,))
            self.conn.commit()
            return cursor.rowcount > 0

    async def delete_extension_async(self, extension_id: str) -> bool:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.delete_extension, extension_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            result = await conn.execute("DELETE FROM extensions WHERE extension_id = $1", (extension_id,))
            return bool(result and not result.startswith("DELETE 0"))

    def skill_ids_under_path(self, root: Path | str) -> list[str]:
        prefix = Path(root).resolve()
        if self.backend_type == "postgres":
            return self._run_sync(self.skill_ids_under_path_async, root)
        with self._lock:
            rows = self.conn.execute("SELECT skill_id, disk_path FROM skills").fetchall()
        return sorted(
            {
                str(row["skill_id"])
                for row in rows
                if Path(str(row["disk_path"])).resolve().is_relative_to(prefix)
            }
        )

    async def skill_ids_under_path_async(self, root: Path | str) -> list[str]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.skill_ids_under_path, root)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT skill_id, disk_path FROM skills")
        prefix = Path(root).resolve()
        return sorted(
            {
                str(row["skill_id"])
                for row in rows
                if Path(str(row["disk_path"])).resolve().is_relative_to(prefix)
            }
        )

    def list_skills(self) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_skills_async)
        with self._lock:
            rows = self.conn.execute("SELECT * FROM skills ORDER BY name ASC").fetchall()
            results = []
            for r in rows:
                if r is None:
                    continue
                d = self._row_to_dict(r)
                if d and d.get("latest_scan_id"):
                    scan_row = self.conn.execute(
                        "SELECT * FROM skill_scans WHERE scan_id = ?",
                        (d["latest_scan_id"],),
                    ).fetchone()
                    if scan_row:
                        d["scan"] = self._row_to_dict(scan_row)
                results.append(d)
            return results

    async def list_skills_async(self) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_skills)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM skills ORDER BY name ASC")
            results = []
            for r in rows:
                if r is None:
                    continue
                d = self._row_to_dict(r)
                if d and d.get("latest_scan_id"):
                    scan_row = await conn.fetchrow(
                        "SELECT * FROM skill_scans WHERE scan_id = $1",
                        d["latest_scan_id"],
                    )
                    if scan_row:
                        d["scan"] = self._row_to_dict(scan_row)
                results.append(d)
            return results

    def delete_skill_revision(self, revision_id: str) -> bool:
        if self.backend_type == "postgres":
            return self._run_sync(self.delete_skill_revision_async, revision_id)
        with self._lock:
            cursor = self.conn.execute("DELETE FROM skills WHERE revision_id = ?", (revision_id,))
            self.conn.commit()
            return cursor.rowcount > 0

    async def delete_skill_revision_async(self, revision_id: str) -> bool:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.delete_skill_revision, revision_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            result = await conn.execute("DELETE FROM skills WHERE revision_id = $1", (revision_id,))
            return bool(result and not result.startswith("DELETE 0"))

    def set_skill_status(self, skill_id: str, status: str) -> int:
        """Set the lifecycle status of every revision of a skill; returns rows updated."""
        if self.backend_type == "postgres":
            return self._run_sync(self.set_skill_status_async, skill_id, status)
        with self._lock:
            cursor = self.conn.execute(
                "UPDATE skills SET status = ? WHERE skill_id = ?",
                (status, skill_id),
            )
            self.conn.commit()
            return cursor.rowcount

    async def set_skill_status_async(self, skill_id: str, status: str) -> int:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.set_skill_status, skill_id, status)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE skills SET status = $1 WHERE skill_id = $2",
                status,
                skill_id,
            )
            # asyncpg returns an "UPDATE <n>" status tag.
            try:
                return int(result.split()[-1])
            except (ValueError, IndexError):
                return 0

    def acquire_lease_and_attempt(
        self,
        task_id: str,
        worker_id: str,
        *,
        base_tree_sha: str | None = None,
        workspace_path: str | None = None,
        parent_attempt_id: str | None = None,
        branch_label: str | None = None,
        retry_index: int = 0,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """Monotonically increments fencing_token per task and creates lease + attempt."""
        if self.backend_type == "postgres":
            return self._run_sync(
                self.acquire_lease_and_attempt_async,
                task_id,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=workspace_path,
                parent_attempt_id=parent_attempt_id,
                branch_label=branch_label,
                retry_index=retry_index,
                ttl_seconds=ttl_seconds,
            )
        with self._lock:
            max_tok_row = self.conn.execute(
                "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            next_token = (int(max_tok_row["max_tok"]) if max_tok_row else 0) + 1
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat()
            expires = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()

            # Expire any prior unreleased leases if not speculative branching
            if parent_attempt_id is None:
                self.conn.execute(
                    "UPDATE leases SET released_at = ? WHERE task_id = ? AND released_at IS NULL",
                    (now, task_id),
                )

            attempt_id = f"att_{uuid.uuid4().hex[:12]}"
            lease_id = f"lse_{uuid.uuid4().hex[:12]}"

            self.conn.execute(
                """
                INSERT INTO attempts (
                    attempt_id, task_id, parent_attempt_id, branch_label, worker_id,
                    lease_id, fencing_token, base_tree_sha, head_tree_sha,
                    workspace_path, status, started_at, retry_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?)
                """,
                (
                    attempt_id,
                    task_id,
                    parent_attempt_id,
                    branch_label,
                    worker_id,
                    lease_id,
                    next_token,
                    base_tree_sha,
                    base_tree_sha,
                    workspace_path,
                    now,
                    retry_index,
                ),
            )
            self.conn.execute(
                """
                INSERT INTO workers (
                    worker_id, machine_class, capabilities_json, cow_backend,
                    local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                ) VALUES (?, 'worker', '{}', 'apfs_clone', '[]', 'trusted_local', 'HEALTHY', ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET last_heartbeat_at=excluded.last_heartbeat_at
                """,
                (worker_id, now, now),
            )
            self.conn.execute(
                """
                INSERT INTO leases (
                    lease_id, task_id, attempt_id, worker_id,
                    fencing_token, expires_at, renewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (lease_id, task_id, attempt_id, worker_id, next_token, expires, now),
            )
            self.conn.commit()
            return {
                "attempt_id": attempt_id,
                "lease_id": lease_id,
                "task_id": task_id,
                "worker_id": worker_id,
                "fencing_token": next_token,
                "base_tree_sha": base_tree_sha,
                "workspace_path": workspace_path,
                "branch_label": branch_label,
                "expires_at": expires,
            }

    async def acquire_lease_and_attempt_async(
        self,
        task_id: str,
        worker_id: str,
        *,
        base_tree_sha: str | None = None,
        workspace_path: str | None = None,
        parent_attempt_id: str | None = None,
        branch_label: str | None = None,
        retry_index: int = 0,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """Monotonically increments fencing_token per task and creates lease + attempt."""
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.acquire_lease_and_attempt,
                task_id,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=workspace_path,
                parent_attempt_id=parent_attempt_id,
                branch_label=branch_label,
                retry_index=retry_index,
                ttl_seconds=ttl_seconds,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.fetchrow("SELECT task_id FROM tasks WHERE task_id = $1 FOR UPDATE", task_id)
                max_tok_row = await conn.fetchrow(
                    "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = $1",
                    task_id,
                )
                next_token = (int(max_tok_row["max_tok"]) if max_tok_row else 0) + 1
                now_dt = datetime.now(timezone.utc)
                now = now_dt.isoformat()
                expires = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()

                if parent_attempt_id is None:
                    await conn.execute(
                        "UPDATE leases SET released_at = $1 WHERE task_id = $2 AND released_at IS NULL",
                        now,
                        task_id,
                    )

                attempt_id = f"att_{uuid.uuid4().hex[:12]}"
                lease_id = f"lse_{uuid.uuid4().hex[:12]}"

                await conn.execute(
                    """
                    INSERT INTO attempts (
                        attempt_id, task_id, parent_attempt_id, branch_label, worker_id,
                        lease_id, fencing_token, base_tree_sha, head_tree_sha,
                        workspace_path, status, started_at, retry_index
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'RUNNING', $11, $12)
                    """,
                    attempt_id,
                    task_id,
                    parent_attempt_id,
                    branch_label,
                    worker_id,
                    lease_id,
                    next_token,
                    base_tree_sha,
                    base_tree_sha,
                    workspace_path,
                    now,
                    retry_index,
                )
                await conn.execute(
                    """
                    INSERT INTO workers (
                        worker_id, machine_class, capabilities_json, cow_backend,
                        local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                    ) VALUES ($1, 'worker', '{}', 'apfs_clone', '[]', 'trusted_local', 'HEALTHY', $2, $3)
                    ON CONFLICT(worker_id) DO UPDATE SET last_heartbeat_at=excluded.last_heartbeat_at
                    """,
                    worker_id,
                    now,
                    now,
                )
                await conn.execute(
                    """
                    INSERT INTO leases (
                        lease_id, task_id, attempt_id, worker_id,
                        fencing_token, expires_at, renewed_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    lease_id,
                    task_id,
                    attempt_id,
                    worker_id,
                    next_token,
                    expires,
                    now,
                )
                return {
                    "attempt_id": attempt_id,
                    "lease_id": lease_id,
                    "task_id": task_id,
                    "worker_id": worker_id,
                    "fencing_token": next_token,
                    "base_tree_sha": base_tree_sha,
                    "workspace_path": workspace_path,
                    "branch_label": branch_label,
                    "expires_at": expires,
                }

    def reap_expired_leases(self, now: str | None = None) -> list[str]:
        """Finds all tasks in RUNNING/VERIFYING with expired unreleased leases, releases them, and transitions tasks back to QUEUED."""
        if self.backend_type == "postgres":
            return self._run_sync(self.reap_expired_leases_async, now)
        with self._lock:
            now_str = now or utcnow_iso()
            rows = self.conn.execute(
                """
                SELECT DISTINCT t.task_id, t.version, t.active_workspace_tree_sha, t.policy_snapshot_id, t.status
                FROM tasks t
                JOIN leases l ON t.task_id = l.task_id
                WHERE t.status IN ('RUNNING', 'VERIFYING')
                  AND l.released_at IS NULL
                  AND l.expires_at < ?
                """,
                (now_str,),
            ).fetchall()

            reaped_task_ids: list[str] = []
            for r in rows:
                tid = r["task_id"]
                ver = int(r["version"])
                prior_st = r["status"]
                tree_sha = r["active_workspace_tree_sha"]
                policy_id = r["policy_snapshot_id"]

                # Release expired lease(s)
                self.conn.execute(
                    "UPDATE leases SET released_at = ? WHERE task_id = ? AND released_at IS NULL AND expires_at < ?",
                    (now_str, tid, now_str),
                )
                cursor = self.conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'QUEUED', version = version + 1, updated_at = ?
                    WHERE task_id = ? AND version = ?
                    """,
                    (now_str, tid, ver),
                )
                if cursor.rowcount == 1:
                    reaped_task_ids.append(tid)
                    self._append_event_locked(
                        task_id=tid,
                        attempt_id=None,
                        event_type="STATE_QUEUED",
                        prior_state=prior_st,
                        next_state="QUEUED",
                        reason_code="LEASE_EXPIRED",
                        workspace_tree_sha=tree_sha,
                        policy_version=policy_id,
                        payload={"expired_at": now_str},
                        actor="system",
                    )
            self.conn.commit()
            return reaped_task_ids

    async def reap_expired_leases_async(self, now: str | None = None) -> list[str]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.reap_expired_leases, now)
        pool = await self.get_pool()
        now_str = now or utcnow_iso()
        async with pool.acquire() as conn:
            async with conn.transaction():
                if not hasattr(conn, "fetch"):
                    return []
                rows = await conn.fetch(
                    """
                    SELECT DISTINCT t.task_id, t.version, t.active_workspace_tree_sha, t.policy_snapshot_id, t.status
                    FROM tasks t
                    JOIN leases l ON t.task_id = l.task_id
                    WHERE t.status IN ('RUNNING', 'VERIFYING')
                      AND l.released_at IS NULL
                      AND l.expires_at < $1
                    FOR UPDATE OF t
                    """,
                    now_str,
                )
                reaped_task_ids: list[str] = []
                for r in rows:
                    tid = r["task_id"]
                    ver = int(r["version"])
                    prior_st = r["status"]
                    tree_sha = r["active_workspace_tree_sha"]
                    policy_id = r["policy_snapshot_id"]

                    await conn.execute(
                        "UPDATE leases SET released_at = $1 WHERE task_id = $2 AND released_at IS NULL AND expires_at < $1",
                        now_str,
                        tid,
                    )
                    res = await conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'QUEUED', version = version + 1, updated_at = $1
                        WHERE task_id = $2 AND version = $3
                        """,
                        now_str,
                        tid,
                        ver,
                    )
                    if res == "UPDATE 1":
                        reaped_task_ids.append(tid)
                        await self._append_event_async_conn(
                            conn=conn,
                            task_id=tid,
                            attempt_id=None,
                            event_type="STATE_QUEUED",
                            prior_state=prior_st,
                            next_state="QUEUED",
                            reason_code="LEASE_EXPIRED",
                            workspace_tree_sha=tree_sha,
                            policy_version=policy_id,
                            payload={"expired_at": now_str},
                            actor="system",
                        )
                return reaped_task_ids

    def claim_next_task(
        self,
        worker_id: str = "worker-default",
        *,
        base_tree_sha: str | None = None,
        workspace_path: str | None = None,
        ttl_seconds: int = 300,
    ) -> dict[str, Any] | None:
        """Atomically claim the highest priority QUEUED task using SKIP LOCKED (PG) or BEGIN IMMEDIATE (SQLite)."""
        if self.backend_type == "postgres":
            return self._run_sync(
                self.claim_next_task_async,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=workspace_path,
                ttl_seconds=ttl_seconds,
            )
        self.reap_expired_leases()
        with self._lock:
            # B42: a busy database must not fall through to an unprotected
            # claim; retry briefly, then fail visibly.
            begin_error: sqlite3.OperationalError | None = None
            for begin_attempt in range(5):
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    begin_error = None
                    break
                except sqlite3.OperationalError as exc:
                    begin_error = exc
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        break
                    time.sleep(0.02 * (begin_attempt + 1))
            if begin_error is not None:
                raise ClaimTransactionError(
                    f"Could not start the claim transaction: {begin_error}"
                ) from begin_error

            try:
                row = self.conn.execute(self.CLAIM_TASK_SQLITE_SQL).fetchone()
                if not row:
                    self.conn.commit()
                    return None

                task_id = row["task_id"]
                cur_version = int(row["version"])
                policy_id = row["policy_snapshot_id"]
                active_sha = row["active_workspace_tree_sha"]

                max_tok_row = self.conn.execute(
                    "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                next_token = max_tok + 1
                now_dt = datetime.now(timezone.utc)
                now = now_dt.isoformat()
                expires = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()

                # Expire any prior unreleased leases for this task
                self.conn.execute(
                    "UPDATE leases SET released_at = ? WHERE task_id = ? AND released_at IS NULL",
                    (now, task_id),
                )

                attempt_id = f"att_{uuid.uuid4().hex[:12]}"
                lease_id = f"lse_{uuid.uuid4().hex[:12]}"

                self.conn.execute(
                    """
                    INSERT INTO attempts (
                        attempt_id, task_id, parent_attempt_id, branch_label, worker_id,
                        lease_id, fencing_token, base_tree_sha, head_tree_sha,
                        workspace_path, status, started_at, retry_index
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?)
                    """,
                    (
                        attempt_id,
                        task_id,
                        None,
                        None,
                        worker_id,
                        lease_id,
                        next_token,
                        base_tree_sha,
                        base_tree_sha,
                        workspace_path,
                        now,
                        0,
                    ),
                )

                self.conn.execute(
                    """
                    INSERT INTO workers (
                        worker_id, machine_class, capabilities_json, cow_backend,
                        local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                    ) VALUES (?, 'worker', '{}', 'apfs_clone', '[]', 'trusted_local', 'HEALTHY', ?, ?)
                    ON CONFLICT(worker_id) DO UPDATE SET last_heartbeat_at=excluded.last_heartbeat_at
                    """,
                    (worker_id, now, now),
                )

                self.conn.execute(
                    """
                    INSERT INTO leases (
                        lease_id, task_id, attempt_id, worker_id,
                        fencing_token, expires_at, renewed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (lease_id, task_id, attempt_id, worker_id, next_token, expires, now),
                )

                new_tree_sha = base_tree_sha or active_sha
                cursor = self.conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'RUNNING', version = version + 1, active_workspace_tree_sha = ?, updated_at = ?
                    WHERE task_id = ? AND version = ?
                    """,
                    (new_tree_sha, now, task_id, cur_version),
                )
                if cursor.rowcount != 1:
                    raise ConcurrencyFenceError(f"Concurrent update race detected on task {task_id}")

                if max_tok > 0:
                    self._append_event_locked(
                        task_id=task_id,
                        attempt_id=attempt_id,
                        event_type="LEASE_TAKEOVER",
                        prior_state="QUEUED",
                        next_state="RUNNING",
                        reason_code="LEASE_TAKEOVER",
                        workspace_tree_sha=new_tree_sha,
                        policy_version=policy_id,
                        payload={"prior_fencing_token": max_tok, "new_fencing_token": next_token, "worker_id": worker_id, "lease_id": lease_id},
                        actor=worker_id,
                    )

                self._append_event_locked(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    event_type="STATE_RUNNING",
                    prior_state="QUEUED",
                    next_state="RUNNING",
                    reason_code="QUEUE_CLAIMED",
                    workspace_tree_sha=new_tree_sha,
                    policy_version=policy_id,
                    payload={"worker_id": worker_id, "fencing_token": next_token, "lease_id": lease_id},
                    actor=worker_id,
                )

                self.conn.commit()
                claimed_task = self.get_task(task_id) or {}
                claimed_task["attempt_id"] = attempt_id
                claimed_task["lease_id"] = lease_id
                claimed_task["fencing_token"] = next_token
                claimed_task["worker_id"] = worker_id
                claimed_task["expires_at"] = expires
                return claimed_task
            except Exception:
                self.conn.rollback()
                raise

    async def claim_next_task_async(
        self,
        worker_id: str = "worker-default",
        *,
        base_tree_sha: str | None = None,
        workspace_path: str | None = None,
        ttl_seconds: int = 300,
    ) -> dict[str, Any] | None:
        """Atomically claim the highest priority QUEUED task using SELECT ... FOR UPDATE SKIP LOCKED."""
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.claim_next_task,
                worker_id,
                base_tree_sha=base_tree_sha,
                workspace_path=workspace_path,
                ttl_seconds=ttl_seconds,
            )
        await self.reap_expired_leases_async()
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(self.CLAIM_TASK_POSTGRES_SQL)
                if not row:
                    return None

                task_id = row["task_id"]
                cur_version = int(row["version"])
                policy_id = row["policy_snapshot_id"]
                active_sha = row["active_workspace_tree_sha"]

                max_tok_row = await conn.fetchrow(
                    "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = $1",
                    task_id,
                )
                max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                next_token = max_tok + 1
                now_dt = datetime.now(timezone.utc)
                now = now_dt.isoformat()
                expires = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()

                await conn.execute(
                    "UPDATE leases SET released_at = $1 WHERE task_id = $2 AND released_at IS NULL",
                    now,
                    task_id,
                )

                attempt_id = f"att_{uuid.uuid4().hex[:12]}"
                lease_id = f"lse_{uuid.uuid4().hex[:12]}"

                await conn.execute(
                    """
                    INSERT INTO attempts (
                        attempt_id, task_id, parent_attempt_id, branch_label, worker_id,
                        lease_id, fencing_token, base_tree_sha, head_tree_sha,
                        workspace_path, status, started_at, retry_index
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'RUNNING', $11, $12)
                    """,
                    attempt_id,
                    task_id,
                    None,
                    None,
                    worker_id,
                    lease_id,
                    next_token,
                    base_tree_sha,
                    base_tree_sha,
                    workspace_path,
                    now,
                    0,
                )

                await conn.execute(
                    """
                    INSERT INTO workers (
                        worker_id, machine_class, capabilities_json, cow_backend,
                        local_llm_models_json, trust_level, health, last_heartbeat_at, registered_at
                    ) VALUES ($1, 'worker', '{}', 'apfs_clone', '[]', 'trusted_local', 'HEALTHY', $2, $3)
                    ON CONFLICT(worker_id) DO UPDATE SET last_heartbeat_at=excluded.last_heartbeat_at
                    """,
                    worker_id,
                    now,
                    now,
                )

                await conn.execute(
                    """
                    INSERT INTO leases (
                        lease_id, task_id, attempt_id, worker_id,
                        fencing_token, expires_at, renewed_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    lease_id,
                    task_id,
                    attempt_id,
                    worker_id,
                    next_token,
                    expires,
                    now,
                )

                new_tree_sha = base_tree_sha or active_sha
                res = await conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'RUNNING', version = version + 1, active_workspace_tree_sha = $1, updated_at = $2
                    WHERE task_id = $3 AND version = $4
                    """,
                    new_tree_sha,
                    now,
                    task_id,
                    cur_version,
                )
                try:
                    rowcount = int(res.split()[-1])
                except (ValueError, IndexError):
                    rowcount = 0
                if rowcount != 1:
                    raise ConcurrencyFenceError(f"Concurrent update race detected on task {task_id}")

                if max_tok > 0:
                    await self._append_event_async_conn(
                        conn=conn,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        event_type="LEASE_TAKEOVER",
                        prior_state="QUEUED",
                        next_state="RUNNING",
                        reason_code="LEASE_TAKEOVER",
                        workspace_tree_sha=new_tree_sha,
                        policy_version=policy_id,
                        payload={"prior_fencing_token": max_tok, "new_fencing_token": next_token, "worker_id": worker_id, "lease_id": lease_id},
                        actor=worker_id,
                    )

                await self._append_event_async_conn(
                    conn=conn,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    event_type="STATE_RUNNING",
                    prior_state="QUEUED",
                    next_state="RUNNING",
                    reason_code="QUEUE_CLAIMED",
                    workspace_tree_sha=new_tree_sha,
                    policy_version=policy_id,
                    payload={"worker_id": worker_id, "fencing_token": next_token, "lease_id": lease_id},
                    actor=worker_id,
                )

                updated = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1", task_id)
                claimed_task = self._row_to_dict(updated) or {}
                claimed_task["attempt_id"] = attempt_id
                claimed_task["lease_id"] = lease_id
                claimed_task["fencing_token"] = next_token
                claimed_task["worker_id"] = worker_id
                claimed_task["expires_at"] = expires
                return claimed_task

    def update_attempt(
        self,
        attempt_id: str,
        *,
        status: str | None = None,
        head_tree_sha: str | None = None,
        workspace_path: str | None = None,
        failure_class: str | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(
                self.update_attempt_async,
                attempt_id,
                status=status,
                head_tree_sha=head_tree_sha,
                workspace_path=workspace_path,
                failure_class=failure_class,
            )
        with self._lock:
            row = self.conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if not row:
                raise KeyError(f"Attempt not found: {attempt_id}")
            new_status = status or row["status"]
            new_head = head_tree_sha or row["head_tree_sha"]
            new_ws = workspace_path or row["workspace_path"]
            new_fail = failure_class if failure_class is not None else row["failure_class"]
            ended = utcnow_iso() if new_status in ("SUCCEEDED", "FAILED", "CANCELED", "DISCARDED") else row["ended_at"]
            self.conn.execute(
                """
                UPDATE attempts
                SET status = ?, head_tree_sha = ?, workspace_path = ?, failure_class = ?, ended_at = ?
                WHERE attempt_id = ?
                """,
                (new_status, new_head, new_ws, new_fail, ended, attempt_id),
            )
            self.conn.commit()
            updated = self.conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            return self._row_to_dict(updated)  # type: ignore[return-value]

    async def update_attempt_async(
        self,
        attempt_id: str,
        *,
        status: str | None = None,
        head_tree_sha: str | None = None,
        workspace_path: str | None = None,
        failure_class: str | None = None,
    ) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.update_attempt,
                attempt_id,
                status=status,
                head_tree_sha=head_tree_sha,
                workspace_path=workspace_path,
                failure_class=failure_class,
            )
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM attempts WHERE attempt_id = $1", attempt_id)
            if not row:
                raise KeyError(f"Attempt not found: {attempt_id}")
            new_status = status or row["status"]
            new_head = head_tree_sha or row["head_tree_sha"]
            new_ws = workspace_path or row["workspace_path"]
            new_fail = failure_class if failure_class is not None else row["failure_class"]
            ended = utcnow_iso() if new_status in ("SUCCEEDED", "FAILED", "CANCELED", "DISCARDED") else row["ended_at"]
            await conn.execute(
                """
                UPDATE attempts
                SET status = $1, head_tree_sha = $2, workspace_path = $3, failure_class = $4, ended_at = $5
                WHERE attempt_id = $6
                """,
                new_status,
                new_head,
                new_ws,
                new_fail,
                ended,
                attempt_id,
            )
            updated = await conn.fetchrow("SELECT * FROM attempts WHERE attempt_id = $1", attempt_id)
            return self._row_to_dict(updated)  # type: ignore[return-value]

    def list_attempts(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "postgres":
            return self._run_sync(self.list_attempts_async, task_id)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM attempts WHERE task_id = ? ORDER BY started_at ASC", (task_id,)
            ).fetchall()
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    async def list_attempts_async(self, task_id: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.list_attempts, task_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM attempts WHERE task_id = $1 ORDER BY started_at ASC", task_id
            )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_lease(self, lease_id: str) -> dict[str, Any] | None:
        if self.backend_type == "postgres":
            return self._run_sync(self.get_lease_async, lease_id)
        with self._lock:
            row = self.conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            return self._row_to_dict(row)

    async def get_lease_async(self, lease_id: str) -> dict[str, Any] | None:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_lease, lease_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM leases WHERE lease_id = $1", lease_id)
            return self._row_to_dict(row)

    def renew_lease(self, lease_id: str, fencing_token: int, ttl_seconds: int = 300) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(self.renew_lease_async, lease_id, fencing_token, ttl_seconds=ttl_seconds)
        with self._lock:
            row = self.conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            if not row:
                raise KeyError(f"Lease not found: {lease_id}")
            task_id = row["task_id"]
            max_tok_row = self.conn.execute(
                "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
            if int(row["fencing_token"]) != fencing_token or fencing_token < max_tok or row["released_at"] is not None:
                raise ConcurrencyFenceError(
                    f"Stale or mismatched fencing token {fencing_token} (lease token: {row['fencing_token']}, max: {max_tok}, released: {row['released_at'] is not None}) for task {task_id}"
                )
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat()
            cur_exp_dt = datetime.fromisoformat(str(row["expires_at"]))
            target_exp = now_dt + timedelta(seconds=ttl_seconds)
            expires_dt = target_exp if target_exp > cur_exp_dt else (cur_exp_dt + timedelta(seconds=1))
            expires = expires_dt.isoformat()
            self.conn.execute(
                "UPDATE leases SET expires_at = ?, renewed_at = ? WHERE lease_id = ? AND released_at IS NULL",
                (expires, now, lease_id),
            )
            worker_id = row["worker_id"]
            self.conn.execute(
                "UPDATE workers SET last_heartbeat_at = ? WHERE worker_id = ?",
                (now, worker_id),
            )
            self.conn.commit()
            updated = self.conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            return self._row_to_dict(updated)  # type: ignore[return-value]

    async def renew_lease_async(self, lease_id: str, fencing_token: int, ttl_seconds: int = 300) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.renew_lease, lease_id, fencing_token, ttl_seconds=ttl_seconds)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM leases WHERE lease_id = $1", lease_id)
                if not row:
                    raise KeyError(f"Lease not found: {lease_id}")
                task_id = row["task_id"]
                max_tok_row = await conn.fetchrow(
                    "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = $1",
                    task_id,
                )
                max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
                if int(row["fencing_token"]) != fencing_token or fencing_token < max_tok or row["released_at"] is not None:
                    raise ConcurrencyFenceError(
                        f"Stale or mismatched fencing token {fencing_token} (lease token: {row['fencing_token']}, max: {max_tok}, released: {row['released_at'] is not None}) for task {task_id}"
                    )
                now_dt = datetime.now(timezone.utc)
                now = now_dt.isoformat()
                cur_exp_dt = datetime.fromisoformat(str(row["expires_at"]))
                target_exp = now_dt + timedelta(seconds=ttl_seconds)
                expires_dt = target_exp if target_exp > cur_exp_dt else (cur_exp_dt + timedelta(seconds=1))
                expires = expires_dt.isoformat()
                await conn.execute(
                    "UPDATE leases SET expires_at = $1, renewed_at = $2 WHERE lease_id = $3 AND released_at IS NULL",
                    expires,
                    now,
                    lease_id,
                )
                worker_id = row["worker_id"]
                await conn.execute(
                    "UPDATE workers SET last_heartbeat_at = $1 WHERE worker_id = $2",
                    now,
                    worker_id,
                )
                updated = await conn.fetchrow("SELECT * FROM leases WHERE lease_id = $1", lease_id)
                return self._row_to_dict(updated)  # type: ignore[return-value]

    def release_lease(self, lease_id: str, fencing_token: int | None = None) -> dict[str, Any]:
        if self.backend_type == "postgres":
            return self._run_sync(self.release_lease_async, lease_id, fencing_token=fencing_token)
        with self._lock:
            row = self.conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            if not row:
                raise KeyError(f"Lease not found: {lease_id}")
            task_id = row["task_id"]
            max_tok_row = self.conn.execute(
                "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
            if fencing_token is not None and (int(row["fencing_token"]) != fencing_token or fencing_token < max_tok):
                raise ConcurrencyFenceError(
                    f"Fencing token mismatch or stale on release: provided {fencing_token}, max {max_tok}, lease has {row['fencing_token']}"
                )
            now = utcnow_iso()
            self.conn.execute(
                "UPDATE leases SET released_at = ? WHERE lease_id = ? AND released_at IS NULL",
                (now, lease_id),
            )
            self.conn.commit()
            updated = self.conn.execute("SELECT * FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            return self._row_to_dict(updated)  # type: ignore[return-value]

    async def release_lease_async(self, lease_id: str, fencing_token: int | None = None) -> dict[str, Any]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.release_lease, lease_id, fencing_token=fencing_token)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM leases WHERE lease_id = $1", lease_id)
            if not row:
                raise KeyError(f"Lease not found: {lease_id}")
            task_id = row["task_id"]
            max_tok_row = await conn.fetchrow(
                "SELECT COALESCE(MAX(fencing_token), 0) AS max_tok FROM leases WHERE task_id = $1",
                task_id,
            )
            max_tok = int(max_tok_row["max_tok"]) if max_tok_row else 0
            if fencing_token is not None and (int(row["fencing_token"]) != fencing_token or fencing_token < max_tok):
                raise ConcurrencyFenceError(
                    f"Fencing token mismatch or stale on release: provided {fencing_token}, max {max_tok}, lease has {row['fencing_token']}"
                )
            now = utcnow_iso()
            await conn.execute(
                "UPDATE leases SET released_at = $1 WHERE lease_id = $2 AND released_at IS NULL",
                now,
                lease_id,
            )
            updated = await conn.fetchrow("SELECT * FROM leases WHERE lease_id = $1", lease_id)
            return self._row_to_dict(updated)  # type: ignore[return-value]
