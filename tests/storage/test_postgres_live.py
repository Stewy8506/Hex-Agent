"""Live PostgreSQL lane, run by CI against a service container.

Skipped locally unless ``HEX_TEST_PG_DSN`` points at a real server with the
Alembic-managed HEX schema applied.
"""

from __future__ import annotations

import os
import unittest

from harness_core.core.models import TaskSubmitRequest
from harness_core.storage.db import LedgerStore

PG_DSN = os.environ.get("HEX_TEST_PG_DSN", "").strip()


@unittest.skipUnless(PG_DSN, "HEX_TEST_PG_DSN is not set (no PostgreSQL server available)")
class TestPostgresLive(unittest.TestCase):
    def setUp(self) -> None:
        self.store = LedgerStore(PG_DSN)
        self.task = self.store.submit_task(TaskSubmitRequest(goal="postgres live"))

    def tearDown(self) -> None:
        self.store.close()

    def test_task_round_trip_and_tree_sha(self) -> None:
        task_id = self.task["task_id"]
        self.assertEqual(self.store.set_active_workspace_tree_sha(task_id, "cafebabe"), 1)
        row = self.store.fetch_one_sql("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        self.assertIsNotNone(row)
        self.assertEqual(row["active_workspace_tree_sha"], "cafebabe")

    def test_memory_service_round_trip(self) -> None:
        from harness_core.core.router import GovernedMemoryService

        service = GovernedMemoryService(self.store)
        saved = service.write_memory(scope="project", project_id="p1", subject="s", content="c")
        self.assertTrue(str(saved["memory_id"]).startswith("mem_"))
        forgotten = service.forget_memory(saved["memory_id"])
        self.assertEqual(forgotten["status"], "expired")
        self.assertEqual(service.retrieve_memories(project_id="p1"), [])
