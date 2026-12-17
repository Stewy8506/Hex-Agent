"""Tests for schema versioning and the explicit DDL bootstrap."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from harness_core.storage.db import LedgerStore


class TestSchemaVersioning(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.db_path = self.tmp / "ledger.db"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fresh_database_records_schema_version(self) -> None:
        ledger = LedgerStore(self.db_path)
        try:
            row = ledger.conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            self.assertEqual(row[0], str(LedgerStore.SCHEMA_VERSION))
        finally:
            ledger.close()

    def test_missing_column_is_restored_idempotently(self) -> None:
        ledger = LedgerStore(self.db_path)
        ledger.close()
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("ALTER TABLE tasks DROP COLUMN title_provenance")
        for _ in range(2):  # second open proves idempotence
            ledger = LedgerStore(self.db_path)
            try:
                columns = {
                    row[1] for row in ledger.conn.execute("PRAGMA table_info(tasks)").fetchall()
                }
                self.assertIn("title_provenance", columns)
            finally:
                ledger.close()

    def test_genuine_ddl_error_is_not_swallowed(self) -> None:
        class _Cursor:
            def fetchall(self) -> list:
                return []

        class _LockedConn:
            def execute(self, sql: str, *args: object):
                if sql.startswith("PRAGMA"):
                    return _Cursor()
                raise sqlite3.OperationalError("database is locked")

        store = LedgerStore.__new__(LedgerStore)
        store.conn = _LockedConn()
        with self.assertRaises(sqlite3.OperationalError):
            store._ensure_column("tasks", "missing", "ALTER TABLE tasks ADD COLUMN missing TEXT;")
