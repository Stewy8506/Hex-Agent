"""Backend-portable ledger helpers: SQLite behaviour and PostgreSQL SQL translation."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness_core.core.models import TaskSubmitRequest
from harness_core.storage.db import LedgerStore


class FakePostgresConnection:
    """Records SQL and returns canned asyncpg-shaped rows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def execute(self, sql: str, *params: object) -> str:
        self.calls.append((sql, params))
        return "UPDATE 1"

    async def fetch(self, sql: str, *params: object) -> list[dict]:
        self.calls.append((sql, params))
        return [{"task_id": "t1"}]

    async def fetchrow(self, sql: str, *params: object) -> dict:
        self.calls.append((sql, params))
        return {"task_id": "t1"}

    def transaction(self):
        class _Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info: object) -> bool:
                return False

        return _Transaction()


class FakePool:
    def __init__(self, connection: FakePostgresConnection) -> None:
        self.connection = connection

    def acquire(self):
        class _Acquire:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc_info: object) -> bool:
                return False

        connection = self.connection
        return _Acquire()


class TestSQLiteHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LedgerStore(Path(self._tmp.name) / "ledger.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_set_active_workspace_tree_sha(self) -> None:
        task = self.store.submit_task(TaskSubmitRequest(goal="tree"))
        self.assertEqual(self.store.set_active_workspace_tree_sha(task["task_id"], "deadbeef"), 1)
        row = self.store.fetch_one_sql(
            "SELECT active_workspace_tree_sha FROM tasks WHERE task_id = ?", (task["task_id"],)
        )
        self.assertEqual(row["active_workspace_tree_sha"], "deadbeef")

    def test_execute_many_is_atomic(self) -> None:
        self.store.execute_sql("CREATE TABLE IF NOT EXISTS audit_probe (id TEXT PRIMARY KEY, value TEXT)")
        with self.assertRaises(sqlite3.OperationalError):
            self.store.execute_many_sql(
                [
                    ("INSERT INTO audit_probe (id, value) VALUES (?, ?)", ("a", "1")),
                    ("INSERT INTO missing_table (id) VALUES (?)", ("b",)),
                ]
            )
        self.assertEqual(self.store.fetch_all_sql("SELECT * FROM audit_probe"), [])

    def test_fetch_helpers(self) -> None:
        task = self.store.submit_task(TaskSubmitRequest(goal="helpers"))
        one = self.store.fetch_one_sql("SELECT task_id FROM tasks WHERE task_id = ?", (task["task_id"],))
        self.assertEqual(one["task_id"], task["task_id"])
        self.assertIsNone(self.store.fetch_one_sql("SELECT task_id FROM tasks WHERE task_id = ?", ("nope",)))
        self.assertEqual(len(self.store.fetch_all_sql("SELECT task_id FROM tasks")), 1)


class TestPostgresTranslation(unittest.TestCase):
    """The PostgreSQL branch is exercised with a fake asyncpg pool."""

    def setUp(self) -> None:
        self.store = LedgerStore("postgresql://mock:pass@127.0.0.1:5432/mock_db")
        self.connection = FakePostgresConnection()
        self.pool = FakePool(self.connection)

    def tearDown(self) -> None:
        self.store.close()

    def _patched_pool(self):
        async def fake_pool():
            return self.pool

        return patch.object(self.store, "get_pool", new=fake_pool)

    def test_execute_uses_positional_placeholders(self) -> None:
        with self._patched_pool():
            count = asyncio.run(
                self.store.execute_sql_async("UPDATE tasks SET goal = ? WHERE task_id = ?", ("g", "t1"))
            )
        self.assertEqual(count, 1)
        sql, params = self.connection.calls[0]
        self.assertIn("$1", sql)
        self.assertIn("$2", sql)
        self.assertNotIn("?", sql)
        self.assertEqual(params, ("g", "t1"))

    def test_fetchrow_and_fetch(self) -> None:
        with self._patched_pool():
            row = asyncio.run(self.store.fetch_one_sql_async("SELECT * FROM tasks WHERE task_id = ?", ("t1",)))
            rows = asyncio.run(self.store.fetch_all_sql_async("SELECT * FROM tasks"))
        self.assertEqual(row, {"task_id": "t1"})
        self.assertEqual(rows, [{"task_id": "t1"}])

    def test_execute_many_runs_in_one_transaction(self) -> None:
        with self._patched_pool():
            total = asyncio.run(
                self.store.execute_many_sql_async(
                    [
                        ("INSERT INTO a VALUES (?)", (1,)),
                        ("INSERT INTO b VALUES (?)", (2,)),
                    ]
                )
            )
        self.assertEqual(total, 2)
        self.assertEqual(len(self.connection.calls), 2)

    def test_memory_service_writes_through_helpers(self) -> None:
        from harness_core.core.router import GovernedMemoryService

        service = GovernedMemoryService(self.store)
        with self._patched_pool():
            saved = service.write_memory(scope="project", project_id="p1", subject="s", content="c")
        self.assertEqual(saved, {"task_id": "t1"})
        sql, params = self.connection.calls[0]
        self.assertIn("INSERT INTO memories", sql)
        self.assertIn("$1", sql)
        self.assertEqual(len(params), 12)
