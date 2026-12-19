"""Tests for the control-plane audit log."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness_core.audit import AuditLog


class TestAuditLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log = AuditLog(Path(self._tmp.name) / "audit.db")

    def tearDown(self) -> None:
        self.log.close()
        self._tmp.cleanup()

    def test_records_newest_first(self) -> None:
        self.log.record(actor="operator", action="auth.login")
        self.log.record(actor="operator", action="api.mutation", route="/v1/tasks", method="POST", outcome="error", detail="status=400")
        entries = self.log.entries()
        self.assertEqual([entry["action"] for entry in entries], ["api.mutation", "auth.login"])
        self.assertEqual(entries[0]["route"], "/v1/tasks")
        self.assertEqual(entries[0]["outcome"], "error")

    def test_limit_is_bounded(self) -> None:
        for index in range(5):
            self.log.record(actor="operator", action=f"event.{index}")
        self.assertEqual(len(self.log.entries(limit=2)), 2)
        self.assertEqual(len(self.log.entries(limit=0)), 1)  # clamped up
        self.assertEqual(len(self.log.entries(limit=5000)), 5)  # clamped down

    def test_detail_is_truncated(self) -> None:
        self.log.record(actor="operator", action="api.mutation", detail="x" * 1000)
        self.assertEqual(len(self.log.entries()[0]["detail"]), 300)

    def test_persists_across_reopen(self) -> None:
        self.log.record(actor="operator", action="persisted")
        path = self.log.path
        self.log.close()
        reopened = AuditLog(path)
        try:
            self.assertEqual(reopened.entries()[0]["action"], "persisted")
        finally:
            reopened.close()
        self.log = AuditLog(path)  # keep tearDown valid


class TestAuditFieldBounds(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log = AuditLog(Path(self._tmp.name) / "audit.db")

    def tearDown(self) -> None:
        self.log.close()
        self._tmp.cleanup()

    def test_record_coerces_and_bounds_fields(self) -> None:
        self.log.record(actor=123, action="api.mutation", route="/x" * 400)
        entry = self.log.entries()[0]
        self.assertEqual(entry["actor"], "123")
        self.assertEqual(len(entry["route"]), 300)
        self.assertEqual(entry["method"], "")
