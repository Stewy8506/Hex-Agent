"""Tests for the pluggable memory provider system."""

from __future__ import annotations

import unittest
from dataclasses import replace
from typing import Any

from harness_core.cognition.memory_provider import (
    BuiltinMemoryProvider,
    MemoryEntry,
    MemoryManager,
    MemoryProvider,
)


class FakeProvider(MemoryProvider):
    def __init__(
        self,
        name: str,
        entries: list[MemoryEntry] | None = None,
        *,
        fail_recall: bool = False,
        fail_write: bool = False,
        fail_shutdown: bool = False,
    ) -> None:
        self.name = name
        self.stored = list(entries or [])
        self.fail_recall = fail_recall
        self.fail_write = fail_write
        self.fail_shutdown = fail_shutdown
        self.recall_calls: list[tuple[str, str]] = []
        self.shutdown_called = False

    def available(self) -> bool:
        return True

    def recall(self, query: str, *, project_id: str, limit: int = 10) -> list[MemoryEntry]:
        self.recall_calls.append((query, project_id))
        if self.fail_recall:
            raise RuntimeError("recall boom")
        return [entry for entry in self.stored if entry.project_id == project_id][:limit]

    def remember(self, entry: MemoryEntry) -> str:
        if self.fail_write:
            raise RuntimeError("write boom")
        saved = replace(entry, entry_id=f"{self.name}-{len(self.stored) + 1}")
        self.stored.append(saved)
        return saved.entry_id

    def forget(self, entry_id: str) -> bool:
        before = len(self.stored)
        self.stored = [entry for entry in self.stored if entry.entry_id != entry_id]
        return len(self.stored) < before

    def shutdown(self) -> None:
        if self.fail_shutdown:
            raise RuntimeError("shutdown boom")
        self.shutdown_called = True


def _entry(entry_id: str, *, project: str = "p1", content: str = "x") -> MemoryEntry:
    return MemoryEntry(entry_id=entry_id, subject="s", content=content, project_id=project)


class TestMemoryManager(unittest.TestCase):
    def setUp(self) -> None:
        self.external = FakeProvider("external", [_entry("e1", content="external")])
        self.builtin = FakeProvider("builtin", [_entry("b1", content="builtin")])
        self.manager = MemoryManager([self.external], builtin=self.builtin)
        self.manager.bind("p1", provider="external")

    def test_recall_merges_external_then_builtin(self) -> None:
        entries = self.manager.recall("query")
        self.assertEqual([entry.entry_id for entry in entries], ["e1", "b1"])
        self.assertEqual(self.external.recall_calls, [("query", "p1")])

    def test_recall_dedupes_and_respects_limit(self) -> None:
        self.external.stored.append(_entry("b1", content="duplicate id"))
        self.assertEqual([e.entry_id for e in self.manager.recall("q", limit=1)], ["e1"])
        self.assertEqual(len(self.manager.recall("q")), 2)

    def test_recall_is_fail_open(self) -> None:
        self.external.fail_recall = True
        self.assertEqual([entry.entry_id for entry in self.manager.recall("q")], ["b1"])

    def test_remember_routes_to_external_and_falls_back(self) -> None:
        self.assertEqual(self.manager.remember(_entry("", content="new")), "external-2")
        self.external.fail_write = True
        self.assertEqual(self.manager.remember(_entry("", content="fallback")), "builtin-2")

    def test_forget_checks_external_then_builtin(self) -> None:
        self.assertTrue(self.manager.forget("e1"))
        self.assertTrue(self.manager.forget("b1"))
        self.assertFalse(self.manager.forget("missing"))

    def test_bind_unknown_provider_raises(self) -> None:
        with self.assertRaises(KeyError):
            self.manager.bind("p1", provider="nope")

    def test_profile_binding_isolates_projects(self) -> None:
        self.manager.bind("p2", provider="external")
        self.manager.recall("q")
        self.assertEqual(self.external.recall_calls[-1], ("q", "p2"))
        self.assertEqual(self.manager.project_id, "p2")

    def test_shutdown_reports_each_provider(self) -> None:
        self.external.fail_shutdown = True
        results = self.manager.shutdown()
        self.assertTrue(results["external"].startswith("error:"))
        self.assertEqual(results["builtin"], "closed")
        self.assertTrue(self.builtin.shutdown_called)


    def test_remember_without_providers_raises(self) -> None:
        manager = MemoryManager()
        with self.assertRaises(RuntimeError):
            manager.remember(_entry("", content="x"))

    def test_forget_continues_when_external_fails(self) -> None:
        from unittest.mock import patch

        with patch.object(self.external, "forget", side_effect=RuntimeError("forget boom")):
            self.assertTrue(self.manager.forget("b1"))

    def test_register_replaces_a_provider(self) -> None:
        replacement = FakeProvider("external")
        self.manager.register(replacement)
        self.assertIn("external", self.manager.provider_names())
        self.assertIs(self.manager._providers["external"], replacement)


class FakeGovernedService:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.written: list[dict[str, Any]] = []

    def write_memory(self, **kwargs: Any) -> dict[str, Any]:
        self.written.append(kwargs)
        row = {"memory_id": f"mem_{len(self.rows) + 1}", "project_id": kwargs.get("project_id"), "subject": kwargs.get("subject"), "content": kwargs.get("content"), "scope": kwargs.get("scope"), "confidence": kwargs.get("confidence")}
        self.rows[row["memory_id"]] = row
        return row

    def retrieve_memories(self, *, project_id: str, query: str = "") -> list[dict[str, Any]]:
        return [row for row in self.rows.values() if row["project_id"] == project_id]

    def forget_memory(self, memory_id: str) -> dict[str, Any]:
        return self.rows.pop(memory_id)  # KeyError when missing


class TestBuiltinMemoryProvider(unittest.TestCase):
    def test_round_trip_with_governed_service(self) -> None:
        service = FakeGovernedService()
        provider = BuiltinMemoryProvider(service)
        entry_id = provider.remember(MemoryEntry(entry_id="", subject="s", content="c", project_id="p1"))
        self.assertEqual(entry_id, "mem_1")
        self.assertEqual(service.written[0]["project_id"], "p1")
        recalled = provider.recall("q", project_id="p1")
        self.assertEqual([entry.content for entry in recalled], ["c"])
        self.assertTrue(provider.forget(entry_id))
        self.assertFalse(provider.forget(entry_id))
