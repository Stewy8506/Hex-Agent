"""Authoritative Task Ledger, Append-Only Event Stream, Lease/Fencing Manager, and Call Journal.

Implements PRD Sections 6.1, 6.2, 9, and 10 over SQLite WAL (default zero-config local profile)
or PostgreSQL 16+ connection strings, maintaining cryptographic hash chains on task_events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from harness_core.core.models import (
    PLAN_MODE_ALLOWED_TOOLS,
    VALID_TRANSITIONS,
    TaskBudget,
    TaskState,
    TaskSubmitRequest,
    normalize_task_mode,
    utcnow_iso,
)
from harness_core.storage.comments_store import LedgerCommentsMixin
from harness_core.storage.dialogue_store import LedgerDialogueMixin
from harness_core.storage.journal_store import LedgerJournalMixin
from harness_core.storage.ledger_sync import LedgerSyncMixin
from harness_core.storage.schema import (
    ChainIntegrityReport,
    ClaimTransactionError,
    ConcurrencyFenceError,
    InvalidTransitionError,
    _SyncRunner,
    canonical_json,
    compute_event_hash,
    normalize_param,
    normalize_query,
    sha256_hex,
    validate_dag_topology,
)
from harness_core.storage.workers_leases_store import LedgerWorkersLeasesMixin

import harness_core


class LedgerStore(
    LedgerSyncMixin,
    LedgerWorkersLeasesMixin,
    LedgerJournalMixin,
    LedgerDialogueMixin,
    LedgerCommentsMixin,
):
    """Thread-safe transactional Task Ledger & Call Journal."""

    CLAIM_TASK_POSTGRES_SQL = (
        "SELECT task_id, priority, version, active_workspace_tree_sha, policy_snapshot_id "
        "FROM tasks "
        "WHERE status = 'QUEUED' "
        "ORDER BY priority DESC, created_at ASC "
        "FOR UPDATE SKIP LOCKED "
        "LIMIT 1"
    )
    CLAIM_TASK_SQLITE_SQL = (
        "SELECT task_id, priority, version, active_workspace_tree_sha, policy_snapshot_id "
        "FROM tasks "
        "WHERE status = 'QUEUED' "
        "ORDER BY priority DESC, created_at ASC "
        "LIMIT 1"
    )

    def __init__(
        self,
        db_path: Path | str,
        schema_sql_path: Path | str | None = None,
        min_size: int = 2,
        max_size: int = 20,
        command_timeout: float = 30.0,
    ):
        db_str = str(db_path).strip()
        self.min_size = min_size
        self.max_size = max_size
        self.command_timeout = command_timeout
        self.schema_sql_path = schema_sql_path
        self._lock = threading.RLock()
        self._sync_runner: _SyncRunner | None = None
        self._pool: Any = None
        self._pool_loop: Any = None
        self._search_index: Any = None

        if (
            db_str.startswith("postgresql://")
            or db_str.startswith("postgres://")
            or db_str.startswith("postgresql+asyncpg://")
        ):
            self.backend_type = "postgres"
            self.db_url = db_str
            if db_str.startswith("postgresql+asyncpg://"):
                self.dsn = "postgresql://" + db_str[len("postgresql+asyncpg://"):]
            elif db_str.startswith("postgres://"):
                self.dsn = "postgresql://" + db_str[len("postgres://"):]
            else:
                self.dsn = db_str
            self.db_path = None
            try:
                import asyncpg  # type: ignore[import-not-found]
            except ImportError as exc:
                raise ImportError(
                    "PostgreSQL support requires 'asyncpg'. Install with: pip install .[postgres]"
                ) from exc
            self.conn = None
        else:
            self.backend_type = "sqlite"
            self.db_url = db_str
            self.dsn = db_str
            if db_str.startswith("sqlite:///"):
                clean_path = db_str[len("sqlite:///"):]
                self.db_path = Path(clean_path)
            elif db_str == ":memory:":
                self.db_path = Path(":memory:")
            else:
                self.db_path = Path(db_path)
            if str(self.db_path) != ":memory:" and self.db_path.parent:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=command_timeout)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema(schema_sql_path)
            with self._lock:
                try:
                    self.conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_tasks_queue ON tasks (status, priority DESC, created_at ASC);"
                    )
                    self.conn.commit()
                except Exception:
                    pass

    @property
    def search_index(self) -> Any:
        """Lazily initialize or return the TaskSearchIndex instance."""
        if self._search_index is None:
            from harness_core.capabilities.search import TaskSearchIndex

            if self.backend_type == "sqlite" and self.conn:
                self._search_index = TaskSearchIndex(self.conn)
            else:
                search_db_path = Path.home() / ".hex" / "data" / "task_search.db"
                self._search_index = TaskSearchIndex(search_db_path)
        return self._search_index

    def normalize_query(self, sql: str) -> str:
        return normalize_query(sql, self.backend_type)

    def normalize_params(self, params: tuple[Any, ...] | list[Any]) -> tuple[Any, ...]:
        return tuple(normalize_param(p) for p in params)

    async def get_pool(self) -> Any:
        """Returns or lazily initializes the asyncpg connection pool."""
        if self.backend_type != "postgres":
            return None
        import asyncpg

        loop = asyncio.get_running_loop()
        if self._pool is None or self._pool_loop != loop:
            self._pool = await asyncpg.create_pool(
                self.dsn,
                min_size=self.min_size,
                max_size=self.max_size,
                command_timeout=self.command_timeout,
            )
            self._pool_loop = loop
            try:
                async with self._pool.acquire() as conn:
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_tasks_queue ON tasks (status, priority DESC, created_at ASC);"
                    )
            except Exception:
                pass
        return self._pool

    async def init_pool(self) -> Any:
        """Explicitly initializes the asyncpg connection pool."""
        return await self.get_pool()

    async def close_async(self) -> None:
        """Asynchronously closes the connection pool if open."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            self._pool_loop = None

    def _get_sync_runner(self) -> _SyncRunner:
        with self._lock:
            if self._sync_runner is None:
                self._sync_runner = _SyncRunner()
            return self._sync_runner

    def _run_sync(self, coro_func: Any, *args: Any, **kwargs: Any) -> Any:
        runner = self._get_sync_runner()
        return runner.run(coro_func(*args, **kwargs))

    def close(self) -> None:
        """Synchronously closes database connections / pools."""
        with self._lock:
            if self._sync_runner is not None:
                self._sync_runner.close()
                self._sync_runner = None
            if self.backend_type == "postgres":
                if self._pool is not None:
                    try:
                        loop = asyncio.get_running_loop()
                        if loop.is_running() and self._pool_loop == loop:
                            loop.create_task(self._pool.close())
                    except RuntimeError:
                        asyncio.run(self.close_async())
            elif self.backend_type == "sqlite":
                if self.conn is not None:
                    self.conn.close()
                    self.conn = None

    def _init_schema(self, schema_sql_path: Path | str | None) -> None:
        if schema_sql_path is None:
            # 1. Bundled package schema (storage/migrations or harness_core/migrations)
            for candidate in [
                Path(__file__).resolve().parent / "migrations" / "0001_initial_schema.sql",
                Path(harness_core.__file__).resolve().parent / "migrations" / "0001_initial_schema.sql",
            ]:
                if candidate.is_file():
                    schema_sql_path = candidate
                    break
            if schema_sql_path is None:
                # 2. Repository root migration
                for p in Path(__file__).resolve().parents:
                    candidate = p / "migrations" / "0001_initial_schema.sql"
                    if candidate.is_file():
                        schema_sql_path = candidate
                        break
        if schema_sql_path and Path(schema_sql_path).is_file():
            sql = Path(schema_sql_path).read_text(encoding="utf-8")
            with self._lock:
                if self.conn is not None:
                    self.conn.executescript(sql)
                    self._ensure_column(
                        "tasks",
                        "pinned",
                        "ALTER TABLE tasks ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;",
                    )
                    self._ensure_column(
                        "tasks",
                        "title_provenance",
                        "ALTER TABLE tasks ADD COLUMN title_provenance TEXT NOT NULL DEFAULT 'derived';",
                    )
                    self.conn.execute("""
                        CREATE TABLE IF NOT EXISTS dialogue_turns (
                            turn_id TEXT PRIMARY KEY,
                            task_id TEXT NOT NULL REFERENCES tasks(task_id),
                            turn_index INTEGER NOT NULL,
                            role TEXT NOT NULL,
                            content TEXT NOT NULL,
                            is_active INTEGER NOT NULL DEFAULT 1,
                            branch_id TEXT NOT NULL DEFAULT 'main',
                            metadata_json TEXT NOT NULL DEFAULT '{}',
                            created_at TEXT NOT NULL
                        );
                        """)
                    self.conn.execute("CREATE INDEX IF NOT EXISTS idx_dialogue_turns_lookup ON dialogue_turns (task_id, is_active, turn_index);")
                    self.conn.execute("""
                        CREATE TABLE IF NOT EXISTS approval_leases (
                            lease_id TEXT PRIMARY KEY,
                            task_id TEXT,
                            command_prefix TEXT,
                            allowed_paths_json TEXT NOT NULL DEFAULT '[]',
                            scope TEXT NOT NULL DEFAULT 'temporal',
                            ttl_seconds INTEGER NOT NULL DEFAULT 900,
                            granted_at REAL NOT NULL,
                            expires_at REAL NOT NULL,
                            is_revoked INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL,
                            bindings_json TEXT NOT NULL DEFAULT '{}'
                        );
                        """)
                    self.conn.execute("CREATE INDEX IF NOT EXISTS idx_approval_leases_lookup ON approval_leases (is_revoked, expires_at);")
                    self._ensure_column(
                        "approval_leases",
                        "bindings_json",
                        "ALTER TABLE approval_leases ADD COLUMN bindings_json TEXT NOT NULL DEFAULT '{}';",
                    )
                    self._ensure_column(
                        "proof_bundles",
                        "signed_proof_json",
                        "ALTER TABLE proof_bundles ADD COLUMN signed_proof_json TEXT;",
                    )
                    self.conn.execute("""
                        CREATE TABLE IF NOT EXISTS extensions (
                            extension_id TEXT PRIMARY KEY,
                            version TEXT NOT NULL,
                            name TEXT NOT NULL,
                            description TEXT NOT NULL DEFAULT '',
                            enabled INTEGER NOT NULL DEFAULT 0,
                            status TEXT NOT NULL DEFAULT 'candidate',
                            source_kind TEXT NOT NULL DEFAULT 'local',
                            source_ref TEXT NOT NULL DEFAULT '',
                            manifest_sha256 TEXT NOT NULL,
                            manifest_json TEXT NOT NULL,
                            installed_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        );
                    """)
                    self.conn.execute("CREATE INDEX IF NOT EXISTS idx_extensions_enabled ON extensions (enabled, name);")
                    self.conn.execute("""
                        CREATE TABLE IF NOT EXISTS task_comments (
                            comment_id TEXT PRIMARY KEY,
                            task_id TEXT NOT NULL,
                            author TEXT NOT NULL DEFAULT 'operator',
                            file TEXT NOT NULL DEFAULT '',
                            line INTEGER,
                            body TEXT NOT NULL,
                            created_at TEXT NOT NULL
                        );
                    """)
                    self.conn.execute("CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments (task_id, created_at);")
                    self._ensure_schema_version()
                    self.conn.commit()

    SCHEMA_VERSION = 1

    def _ensure_column(self, table: str, column: str, ddl: str) -> bool:
        """Add *column* only when it is missing; a real database error propagates."""
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        if column in {str(row[1]) for row in rows}:
            return False
        self.conn.execute(ddl)
        return True

    def _ensure_schema_version(self) -> None:
        """Record the schema version this database was bootstrapped to."""
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )
        self.conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(self.SCHEMA_VERSION),),
        )

    def _row_to_dict(self, row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        for k in list(d.keys()):
            if k.endswith("_json"):
                base_key = k[:-5]
                val = d[k]
                if isinstance(val, str):
                    try:
                        d[base_key] = json.loads(val)
                    except json.JSONDecodeError:
                        d[base_key] = val
                elif isinstance(val, (dict, list)):
                    d[base_key] = val
        constraints_val = d.get("constraints")
        if isinstance(constraints_val, dict) and constraints_val.get("mode"):
            d.setdefault("mode", constraints_val["mode"])
        return d

    # ------------------------------------------------------------------
    # Backend-portable SQL helpers (same '?' placeholders on both backends)
    # ------------------------------------------------------------------

    def execute_sql(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> int:
        """Execute a write statement on either backend; returns the affected count."""
        if self.backend_type == "postgres":
            return self._run_sync(self.execute_sql_async, sql, tuple(params))
        with self._lock:
            cursor = self.conn.execute(sql, tuple(params))
            self.conn.commit()
            return int(cursor.rowcount or 0)

    async def execute_sql_async(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            status = await conn.execute(self.normalize_query(sql), *params)
        return int(str(status).split()[-1]) if status else 0

    def execute_many_sql(self, statements: list[tuple[str, tuple[Any, ...]]]) -> int:
        """Execute several write statements in one transaction (both backends)."""
        if not statements:
            return 0
        if self.backend_type == "postgres":
            return self._run_sync(self.execute_many_sql_async, statements)
        with self._lock:
            total = 0
            try:
                for sql, params in statements:
                    total += int(self.conn.execute(sql, tuple(params)).rowcount or 0)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
            return total

    async def execute_many_sql_async(self, statements: list[tuple[str, tuple[Any, ...]]]) -> int:
        pool = await self.get_pool()
        total = 0
        async with pool.acquire() as conn:
            async with conn.transaction():
                for sql, params in statements:
                    status = await conn.execute(self.normalize_query(sql), *params)
                    total += int(str(status).split()[-1]) if status else 0
        return total

    def fetch_all_sql(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        """Fetch every row as a dict on either backend."""
        if self.backend_type == "postgres":
            return self._run_sync(self.fetch_all_sql_async, sql, tuple(params))
        with self._lock:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = self._row_to_dict(row)
            if item is not None:
                result.append(item)
        return result

    async def fetch_all_sql_async(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(self.normalize_query(sql), *params)
        return [dict(row) for row in rows]

    def fetch_one_sql(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> dict[str, Any] | None:
        """Fetch one row as a dict on either backend."""
        if self.backend_type == "postgres":
            return self._run_sync(self.fetch_one_sql_async, sql, tuple(params))
        with self._lock:
            row = self.conn.execute(sql, tuple(params)).fetchone()
        return self._row_to_dict(row)

    async def fetch_one_sql_async(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(self.normalize_query(sql), *params)
        return dict(row) if row is not None else None

    def set_active_workspace_tree_sha(self, task_id: str, tree_sha: str) -> int:
        """Record a task's active workspace tree SHA on either backend."""
        return self.execute_sql(
            "UPDATE tasks SET active_workspace_tree_sha = ?, updated_at = ? WHERE task_id = ?",
            (tree_sha, utcnow_iso(), task_id),
        )

    # ------------------------------------------------------------------
    # Task Intake & State Machine (FR-001..FR-006, FR-010..FR-013)
    # ------------------------------------------------------------------

    def submit_task(self, req: TaskSubmitRequest | dict[str, Any], policy_snapshot_id: str = "pol-v1.3") -> dict[str, Any]:
        is_dict_input = isinstance(req, dict)
        if is_dict_input:
            initial_status = req.get("status", TaskState.QUEUED.value)
            req = TaskSubmitRequest(**{k: v for k, v in req.items() if k != "status"})
        else:
            initial_status = TaskState.SUBMITTED.value
        if self.backend_type == "postgres":
            return self._run_sync(self.submit_task_async, req, policy_snapshot_id)
        with self._lock:
            if req.idempotency_key:
                existing = self.conn.execute(
                    "SELECT * FROM tasks WHERE idempotency_key = ?", (req.idempotency_key,)
                ).fetchone()
                if existing:
                    return self._row_to_dict(existing)  # type: ignore[return-value]

            task_id = f"tsk_{uuid.uuid4().hex[:12]}"
            now = utcnow_iso()
            budget = TaskBudget.from_dict(req.budget).to_dict()
            constraints = dict(req.constraints or {})
            task_mode = normalize_task_mode(req.mode)
            constraints["mode"] = task_mode
            if task_mode == "plan":
                constraints.setdefault("allowed_tools", sorted(PLAN_MODE_ALLOWED_TOOLS))
            if req.workspace_root:
                constraints["workspace_root"] = req.workspace_root
            if req.steps:
                constraints["requested_steps"] = req.steps
            if req.skill_id:
                constraints["skill_id"] = req.skill_id
            if req.approval_policy:
                constraints["approval_policy"] = req.approval_policy

            mode = req.execution_mode
            if mode == "auto":
                mode = "fast_path" if self._is_fast_path_eligible(req) else "standard"

            pinned_val = 1 if getattr(req, "pinned", False) else 0

            self.conn.execute(
                """
                INSERT INTO tasks (
                    task_id, parent_task_id, project_id, goal, execution_mode,
                    status, priority, deadline_at, budget_json, constraints_json,
                    deliverable, policy_snapshot_id, idempotency_key,
                    active_workspace_tree_sha, version, pinned, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    task_id,
                    req.parent_task_id,
                    req.project_id or "default",
                    req.goal,
                    mode,
                    initial_status,
                    req.priority,
                    req.deadline_at,
                    canonical_json(budget),
                    canonical_json(constraints),
                    req.deliverable,
                    policy_snapshot_id,
                    req.idempotency_key,
                    None,
                    pinned_val,
                    now,
                    now,
                ),
            )
            self._append_event_locked(
                task_id=task_id,
                attempt_id=None,
                event_type="TASK_SUBMITTED",
                prior_state=None,
                next_state=initial_status,
                reason_code="INTAKE_ACCEPTED",
                workspace_tree_sha=None,
                policy_version=policy_snapshot_id,
                payload={"goal": req.goal, "execution_mode": mode, "project_id": req.project_id},
                actor="control_api",
            )
            self.conn.commit()
            try:
                self.search_index.index_task(
                    task_id=task_id,
                    project_id=req.project_id or "default",
                    goal=req.goal,
                    status=initial_status,
                )
            except Exception:
                pass
            return self.get_task(task_id)  # type: ignore[return-value]

    def create_task(self, req: TaskSubmitRequest | dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        """Convenience alias for submit_task supporting dict, model, or kwargs."""
        if req is None:
            return self.submit_task(kwargs)
        if isinstance(req, dict):
            merged = {**req, **kwargs}
            return self.submit_task(merged)
        return self.submit_task(req)

    async def submit_task_async(self, req: TaskSubmitRequest | dict[str, Any], policy_snapshot_id: str = "pol-v1.3") -> dict[str, Any]:
        is_dict_input = isinstance(req, dict)
        if is_dict_input:
            initial_status = req.get("status", TaskState.QUEUED.value)
            req = TaskSubmitRequest(**{k: v for k, v in req.items() if k != "status"})
        else:
            initial_status = TaskState.SUBMITTED.value
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.submit_task, req, policy_snapshot_id)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                if req.idempotency_key:
                    existing = await conn.fetchrow(
                        "SELECT * FROM tasks WHERE idempotency_key = $1", req.idempotency_key
                    )
                    if existing:
                        return self._row_to_dict(existing)  # type: ignore[return-value]

                task_id = f"tsk_{uuid.uuid4().hex[:12]}"
                now = utcnow_iso()
                budget = TaskBudget.from_dict(req.budget).to_dict()
                constraints = dict(req.constraints or {})
                if req.workspace_root:
                    constraints["workspace_root"] = req.workspace_root
                if req.steps:
                    constraints["requested_steps"] = req.steps
                if req.skill_id:
                    constraints["skill_id"] = req.skill_id
                if req.approval_policy:
                    constraints["approval_policy"] = req.approval_policy

                mode = req.execution_mode
                if mode == "auto":
                    mode = "fast_path" if self._is_fast_path_eligible(req) else "standard"

                pinned_val = 1 if getattr(req, "pinned", False) else 0

                await conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, parent_task_id, project_id, goal, execution_mode,
                        status, priority, deadline_at, budget_json, constraints_json,
                        deliverable, policy_snapshot_id, idempotency_key,
                        active_workspace_tree_sha, version, pinned, created_at, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, 1, $15, $16, $17)
                    """,
                    task_id,
                    req.parent_task_id,
                    req.project_id or "default",
                    req.goal,
                    mode,
                    initial_status,
                    req.priority,
                    req.deadline_at,
                    canonical_json(budget),
                    canonical_json(constraints),
                    req.deliverable,
                    policy_snapshot_id,
                    req.idempotency_key,
                    None,
                    pinned_val,
                    now,
                    now,
                )
                await self._append_event_async_conn(
                    conn=conn,
                    task_id=task_id,
                    attempt_id=None,
                    event_type="TASK_SUBMITTED",
                    prior_state=None,
                    next_state=initial_status,
                    reason_code="INTAKE_ACCEPTED",
                    workspace_tree_sha=None,
                    policy_version=policy_snapshot_id,
                    payload={"goal": req.goal, "execution_mode": mode, "project_id": req.project_id},
                    actor="control_api",
                )
                row = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1", task_id)
                try:
                    self.search_index.index_task(
                        task_id=task_id,
                        project_id=req.project_id or "default",
                        goal=req.goal,
                        status=initial_status,
                    )
                except Exception:
                    pass
                return self._row_to_dict(row)  # type: ignore[return-value]

    def _is_fast_path_eligible(self, req: TaskSubmitRequest) -> bool:
        """FR-001a: Read-only (R0/R1) tasks with <3 estimated steps qualify for Fast-Path."""
        if req.steps:
            if len(req.steps) >= 3:
                return False
            return all(s.get("risk_class", "R1") in ("R0", "R1") for s in req.steps)
        lowered = req.goal.lower()
        write_keywords = (
            "fix", "edit", "refactor", "write", "modify", "patch",
            "delete", "deploy", "test", "run", "execute", "build", "compile",
            "implement", "create", "add", "update"
        )
        if any(w in lowered for w in write_keywords):
            return False
        return True

    def transition_task(
        self,
        task_id: str,
        next_state: TaskState | str,
        *,
        reason_code: str = "STATE_TRANSITION",
        actor: str = "orchestrator",
        attempt_id: str | None = None,
        workspace_tree_sha: str | None = None,
        fencing_token: int | None = None,
        expected_version: int | None = None,
        payload: dict[str, Any] | None = None,
        terminal_reason: str | None = None,
    ) -> dict[str, Any]:
        """Authoritative CAS state transition with fencing check and append-only event record."""
        if self.backend_type == "postgres":
            return self._run_sync(
                self.transition_task_async,
                task_id,
                next_state,
                reason_code=reason_code,
                actor=actor,
                attempt_id=attempt_id,
                workspace_tree_sha=workspace_tree_sha,
                fencing_token=fencing_token,
                expected_version=expected_version,
                payload=payload,
                terminal_reason=terminal_reason,
            )
        target = TaskState(next_state) if isinstance(next_state, str) else next_state
        with self._lock:
            row = self.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"Task not found: {task_id}")
            current = TaskState(row["status"])
            cur_version = int(row["version"])

            if expected_version is not None and cur_version != expected_version:
                raise ConcurrencyFenceError(
                    f"CAS version mismatch on {task_id}: expected {expected_version}, got {cur_version}"
                )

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

            if target != current and target not in VALID_TRANSITIONS.get(current, set()):
                raise InvalidTransitionError(
                    f"Illegal state transition for {task_id}: {current.value} -> {target.value}"
                )

            now = utcnow_iso()
            new_tree_sha = workspace_tree_sha or row["active_workspace_tree_sha"]
            term_reason = terminal_reason if (target.is_terminal or terminal_reason is not None) else row["terminal_reason"]
            new_deliverable = (payload or {}).get("result") or (payload or {}).get("deliverable") or row["deliverable"]

            cursor = self.conn.execute(
                """
                UPDATE tasks
                SET status = ?, version = version + 1, active_workspace_tree_sha = ?,
                    terminal_reason = ?, updated_at = ?, deliverable = ?
                WHERE task_id = ? AND version = ?
                """,
                (target.value, new_tree_sha, term_reason, now, new_deliverable, task_id, cur_version),
            )
            if cursor.rowcount != 1:
                raise ConcurrencyFenceError(f"Concurrent update race detected on task {task_id}")

            self._append_event_locked(
                task_id=task_id,
                attempt_id=attempt_id,
                event_type=f"STATE_{target.value}",
                prior_state=current.value,
                next_state=target.value,
                reason_code=reason_code,
                workspace_tree_sha=new_tree_sha,
                policy_version=row["policy_snapshot_id"],
                payload=payload or {},
                actor=actor,
            )
            self.conn.commit()
            try:
                self.search_index.update_task_status(task_id, target.value)
            except Exception:
                pass
            return self.get_task(task_id)  # type: ignore[return-value]

    async def transition_task_async(
        self,
        task_id: str,
        next_state: TaskState | str,
        *,
        reason_code: str = "STATE_TRANSITION",
        actor: str = "orchestrator",
        attempt_id: str | None = None,
        workspace_tree_sha: str | None = None,
        fencing_token: int | None = None,
        expected_version: int | None = None,
        payload: dict[str, Any] | None = None,
        terminal_reason: str | None = None,
    ) -> dict[str, Any]:
        """Authoritative CAS state transition with fencing check and append-only event record."""
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(
                self.transition_task,
                task_id,
                next_state,
                reason_code=reason_code,
                actor=actor,
                attempt_id=attempt_id,
                workspace_tree_sha=workspace_tree_sha,
                fencing_token=fencing_token,
                expected_version=expected_version,
                payload=payload,
                terminal_reason=terminal_reason,
            )
        target = TaskState(next_state) if isinstance(next_state, str) else next_state
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1 FOR UPDATE", task_id)
                if not row:
                    raise KeyError(f"Task not found: {task_id}")
                current = TaskState(row["status"])
                cur_version = int(row["version"])

                if expected_version is not None and cur_version != expected_version:
                    raise ConcurrencyFenceError(
                        f"CAS version mismatch on {task_id}: expected {expected_version}, got {cur_version}"
                    )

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

                if target != current and target not in VALID_TRANSITIONS.get(current, set()):
                    raise InvalidTransitionError(
                        f"Illegal state transition for {task_id}: {current.value} -> {target.value}"
                    )

                now = utcnow_iso()
                new_tree_sha = workspace_tree_sha or row["active_workspace_tree_sha"]
                term_reason = terminal_reason if (target.is_terminal or terminal_reason is not None) else row["terminal_reason"]
                new_deliverable = (payload or {}).get("result") or (payload or {}).get("deliverable") or row["deliverable"]

                res = await conn.execute(
                    """
                    UPDATE tasks
                    SET status = $1, version = version + 1, active_workspace_tree_sha = $2,
                        terminal_reason = $3, updated_at = $4, deliverable = $5
                    WHERE task_id = $6 AND version = $7
                    """,
                    target.value,
                    new_tree_sha,
                    term_reason,
                    now,
                    new_deliverable,
                    task_id,
                    cur_version,
                )
                try:
                    rowcount = int(res.split()[-1])
                except (ValueError, IndexError):
                    rowcount = 0
                if rowcount != 1:
                    raise ConcurrencyFenceError(f"Concurrent update race detected on task {task_id}")

                await self._append_event_async_conn(
                    conn=conn,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    event_type=f"STATE_{target.value}",
                    prior_state=current.value,
                    next_state=target.value,
                    reason_code=reason_code,
                    workspace_tree_sha=new_tree_sha,
                    policy_version=row["policy_snapshot_id"],
                    payload=payload or {},
                    actor=actor,
                )
                updated = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1", task_id)
                try:
                    self.search_index.update_task_status(task_id, target.value)
                except Exception:
                    pass
                return self._row_to_dict(updated)  # type: ignore[return-value]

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

    def pin_task(self, task_id: str, pinned: bool = True) -> bool:
        """Pin or unpin a task to exempt or unexempt its workspace artifacts from GC."""
        if self.backend_type == "postgres":
            return self._run_sync(self.pin_task_async, task_id, pinned)
        with self._lock:
            cur = self.conn.execute(
                "UPDATE tasks SET pinned = ?, updated_at = ? WHERE task_id = ?",
                (1 if pinned else 0, utcnow_iso(), task_id),
            )
            self.conn.commit()
            return cur.rowcount > 0

    async def pin_task_async(self, task_id: str, pinned: bool = True) -> bool:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.pin_task, task_id, pinned)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE tasks SET pinned = $1, updated_at = $2 WHERE task_id = $3",
                1 if pinned else 0,
                utcnow_iso(),
                task_id,
            )
            return "UPDATE 1" in res

    def is_task_pinned(self, task_id: str) -> bool:
        """Check whether a task is explicitly pinned."""
        task = self.get_task(task_id)
        if not task:
            return False
        return bool(task.get("pinned", 0))

    def get_terminal_unpinned_tasks_older_than(self, cutoff_iso: str) -> list[dict[str, Any]]:
        """Find terminal unpinned tasks updated before cutoff_iso."""
        if self.backend_type == "postgres":
            return self._run_sync(self.get_terminal_unpinned_tasks_older_than_async, cutoff_iso)
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT task_id, status, updated_at, pinned
                FROM tasks
                WHERE (pinned IS NULL OR pinned = 0)
                  AND status IN ('SUCCEEDED', 'COMPLETED', 'FAILED', 'ABANDONED')
                  AND updated_at < ?
                """,
                (cutoff_iso,),
            ).fetchall()
            return [dict(r) for r in rows]

    async def get_terminal_unpinned_tasks_older_than_async(self, cutoff_iso: str) -> list[dict[str, Any]]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_terminal_unpinned_tasks_older_than, cutoff_iso)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT task_id, status, updated_at, pinned
                FROM tasks
                WHERE (pinned IS NULL OR pinned = 0)
                  AND status IN ('SUCCEEDED', 'COMPLETED', 'FAILED', 'ABANDONED')
                  AND updated_at < $1
                """,
                cutoff_iso,
            )
            return [dict(r) for r in rows]

    def get_active_or_pinned_cas_hashes(self, recent_cutoff_iso: str) -> set[str]:
        """Collect all SHA-256 hashes referenced by active tasks, pinned tasks, or tasks updated >= recent_cutoff_iso."""
        if self.backend_type == "postgres":
            return self._run_sync(self.get_active_or_pinned_cas_hashes_async, recent_cutoff_iso)
        with self._lock:
            protected_query = """
                SELECT task_id FROM tasks
                WHERE pinned = 1
                   OR status NOT IN ('SUCCEEDED', 'COMPLETED', 'FAILED', 'ABANDONED')
                   OR updated_at >= ?
            """
            rows = self.conn.execute(protected_query, (recent_cutoff_iso,)).fetchall()
            protected_task_ids = [r["task_id"] for r in rows]

            hashes: set[str] = set()

            if protected_task_ids:
                # Query in chunks of 500 to avoid SQLite variable limits
                for i in range(0, len(protected_task_ids), 500):
                    chunk = protected_task_ids[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)

                    art_rows = self.conn.execute(
                        f"SELECT sha256 FROM artifacts WHERE task_id IN ({placeholders}) AND sha256 IS NOT NULL",
                        chunk,
                    ).fetchall()
                    for r in art_rows:
                        if r["sha256"]:
                            hashes.add(r["sha256"].lower().strip())

                    pb_rows = self.conn.execute(
                        f"""
                        SELECT git_diff_sha, workspace_tree_sha, runtime_digest
                        FROM proof_bundles WHERE task_id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for r in pb_rows:
                        for k in ("git_diff_sha", "workspace_tree_sha", "runtime_digest"):
                            val = r[k]
                            if val and len(val) >= 8:
                                hashes.add(val.lower().strip())

                    chk_rows = self.conn.execute(
                        f"""
                        SELECT workspace_tree_sha, sha256
                        FROM checkpoints WHERE task_id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for r in chk_rows:
                        for k in ("workspace_tree_sha", "sha256"):
                            val = r[k]
                            if val and len(val) >= 8:
                                hashes.add(val.lower().strip())

                    att_rows = self.conn.execute(
                        f"""
                        SELECT base_tree_sha, head_tree_sha
                        FROM attempts WHERE task_id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for r in att_rows:
                        for k in ("base_tree_sha", "head_tree_sha"):
                            val = r[k]
                            if val and len(val) >= 8:
                                hashes.add(val.lower().strip())

            t_rows = self.conn.execute(
                "SELECT active_workspace_tree_sha FROM tasks WHERE active_workspace_tree_sha IS NOT NULL"
            ).fetchall()
            for r in t_rows:
                val = r["active_workspace_tree_sha"]
                if val and len(val) >= 8:
                    hashes.add(val.lower().strip())

            return hashes

    async def get_active_or_pinned_cas_hashes_async(self, recent_cutoff_iso: str) -> set[str]:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.get_active_or_pinned_cas_hashes, recent_cutoff_iso)
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            protected_rows = await conn.fetch(
                """
                SELECT task_id FROM tasks
                WHERE pinned = 1
                   OR status NOT IN ('SUCCEEDED', 'COMPLETED', 'FAILED', 'ABANDONED')
                   OR updated_at >= $1
                """,
                recent_cutoff_iso,
            )
            protected_ids = [r["task_id"] for r in protected_rows]
            hashes: set[str] = set()

            if protected_ids:
                art_rows = await conn.fetch(
                    "SELECT sha256 FROM artifacts WHERE task_id = ANY($1::text[]) AND sha256 IS NOT NULL",
                    protected_ids,
                )
                for r in art_rows:
                    if r["sha256"]:
                        hashes.add(r["sha256"].lower().strip())

            return hashes

    def vacuum(self, incremental: bool = True) -> None:
        """Run SQLite vacuum to reclaim space. Uses non-blocking incremental_vacuum when incremental=True."""
        if self.backend_type != "sqlite" or self.conn is None:
            return
        with self._lock:
            try:
                if incremental:
                    self.conn.execute("PRAGMA incremental_vacuum;")
                else:
                    self.conn.execute("VACUUM;")
            except Exception as exc:
                logger.debug("Ledger vacuum exception: %s", exc)

    def update_task_goal(self, task_id: str, new_goal: str, provenance: str = "llm") -> bool:
        """Update task goal respecting the provenance hierarchy: USER > LLM > DERIVED."""
        if self.backend_type == "postgres":
            return self._run_sync(self.update_task_goal_async, task_id, new_goal, provenance)

        hierarchy = {"derived": 1, "llm": 2, "user": 3}
        target_rank = hierarchy.get(provenance.lower(), 2)

        with self._lock:
            row = self.conn.execute(
                "SELECT goal, title_provenance FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if not row:
                self.ensure_task_exists(task_id, goal=new_goal)
                row = self.conn.execute(
                    "SELECT goal, title_provenance FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()

            current_prov = (row["title_provenance"] if "title_provenance" in row.keys() else "derived") or "derived"
            current_rank = hierarchy.get(str(current_prov).lower(), 1)

            # Strict provenance gate: never overwrite higher provenance
            if current_rank > target_rank:
                return False

            old_goal = row["goal"]
            now = utcnow_iso()
            try:
                self.conn.execute(
                    "UPDATE tasks SET goal = ?, title_provenance = ?, updated_at = ? WHERE task_id = ?",
                    (new_goal, provenance.lower(), now, task_id),
                )
            except sqlite3.OperationalError:
                self.conn.execute(
                    "UPDATE tasks SET goal = ?, updated_at = ? WHERE task_id = ?",
                    (new_goal, now, task_id),
                )
            self.conn.commit()

            try:
                self.record_event(
                    task_id=task_id,
                    event_type="TASK_TITLE_UPDATED",
                    reason_code="TITLE_SYNTHESIS",
                    payload={
                        "old_goal": old_goal,
                        "new_goal": new_goal,
                        "provenance": provenance.lower(),
                    },
                )
            except Exception:
                pass

            return True

    async def update_task_goal_async(self, task_id: str, new_goal: str, provenance: str = "llm") -> bool:
        if self.backend_type == "sqlite":
            return await asyncio.to_thread(self.update_task_goal, task_id, new_goal, provenance)

        hierarchy = {"derived": 1, "llm": 2, "user": 3}
        target_rank = hierarchy.get(provenance.lower(), 2)

        pool = await self.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT goal, title_provenance FROM tasks WHERE task_id = $1",
                task_id,
            )
            if not row:
                await self.ensure_task_exists_async(task_id, goal=new_goal)
                row = await conn.fetchrow(
                    "SELECT goal, title_provenance FROM tasks WHERE task_id = $1",
                    task_id,
                )

            current_prov = (row["title_provenance"] if "title_provenance" in row.keys() else "derived") or "derived"
            current_rank = hierarchy.get(str(current_prov).lower(), 1)

            if current_rank > target_rank:
                return False

            old_goal = row["goal"]
            now = utcnow_iso()
            try:
                await conn.execute(
                    "UPDATE tasks SET goal = $1, title_provenance = $2, updated_at = $3 WHERE task_id = $4",
                    new_goal, provenance.lower(), now, task_id,
                )
            except Exception:
                await conn.execute(
                    "UPDATE tasks SET goal = $1, updated_at = $2 WHERE task_id = $3",
                    new_goal, now, task_id,
                )

            try:
                await self.record_event_async(
                    task_id=task_id,
                    event_type="TASK_TITLE_UPDATED",
                    reason_code="TITLE_SYNTHESIS",
                    payload={
                        "old_goal": old_goal,
                        "new_goal": new_goal,
                        "provenance": provenance.lower(),
                    },
                )
            except Exception:
                pass

            return True

