"""Tests for the post-task reflection path (synthesis and suppression)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness_core.vendor_paths import get_harness2_dir

_VENDOR_HARNESS2 = get_harness2_dir()
if str(_VENDOR_HARNESS2) not in sys.path and _VENDOR_HARNESS2.is_dir():
    sys.path.insert(0, str(_VENDOR_HARNESS2))

from harness_core.core.reflection_runner import ReflectionMixin  # noqa: E402


class _Host(ReflectionMixin):
    def __init__(self, *, memory=None, ledger=None, router=None) -> None:
        self.memory = memory
        self.ledger = ledger
        self.router = router


class FakeSynthesizer:
    instances: list[FakeSynthesizer] = []
    fail = False

    def __init__(self, router=None, workspace_root=None) -> None:
        self.router = router
        self.workspace_root = workspace_root
        type(self).instances.append(self)

    def synthesize_lesson(self, **kwargs):
        if type(self).fail:
            raise RuntimeError("synthesis boom")
        return SimpleNamespace(
            lesson_id="les_1",
            verified_solution="use a lock",
            avoid_invariant="never mutate shared state",
            source_nodes=["a.py"],
        )

    def append_to_lessons_md(self, lesson, workspace_root=None):
        return Path(workspace_root) / ".hex" / "reflections" / "LESSONS.md"


class RecordingLedger:
    def __init__(self, fail: bool = False) -> None:
        self.events: list[dict] = []
        self.fail = fail

    def record_event(self, **kwargs):
        if self.fail:
            raise RuntimeError("ledger down")
        self.events.append(kwargs)


class RecordingLifecycle:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def record_reflection(self, *args, **kwargs) -> None:
        self.calls.append((args, kwargs))


class RecordingGuardrails:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def record_avoid_invariant(self, value: str) -> None:
        self.calls.append(value)


class TestPostTaskReflection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        FakeSynthesizer.instances = []
        FakeSynthesizer.fail = False

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call(self, host: _Host) -> dict:
        return host._handle_post_task_reflection(
            task_id="tsk_1",
            goal="fix the bug",
            workspace_root=self.ws,
            error_traces=["grep: boom"],
            modified_files=["a.py"],
            source_nodes=["a.py"],
            final_patch="--- diff",
        )

    def test_suppressed_writes_pending_candidate(self) -> None:
        ledger = RecordingLedger()
        host = _Host(ledger=ledger)
        with patch("harness_core.config_loader.get_auto_reflect_policy", return_value={}), patch(
            "harness_core.config_loader.should_execute_background_reflection",
            return_value=(False, "hardware gated"),
        ):
            result = self._call(host)
        self.assertEqual(result["status"], "suppressed")
        self.assertEqual(result["reason"], "hardware gated")
        pending = json.loads(Path(result["pending_file"]).read_text(encoding="utf-8"))
        self.assertEqual(pending[0]["task_id"], "tsk_1")
        self.assertEqual(pending[0]["status"], "pending")
        self.assertEqual(pending[0]["suppression_reason"], "hardware gated")
        self.assertEqual(ledger.events[0]["event_type"], "REFLECTION_SUPPRESSED")

    def test_synthesis_records_lifecycle_guardrail_and_ledger(self) -> None:
        ledger = RecordingLedger()
        lifecycle = RecordingLifecycle()
        guardrails = RecordingGuardrails()
        memory = SimpleNamespace(lifecycle_mgr=lifecycle, guardrails_mgr=guardrails)
        host = _Host(memory=memory, ledger=ledger)
        with patch("harness_core.config_loader.get_auto_reflect_policy", return_value={}), patch(
            "harness_core.config_loader.should_execute_background_reflection",
            return_value=(True, "ok"),
        ), patch("harness_core.cognition.reflection.ReflectionSynthesizer", FakeSynthesizer):
            result = self._call(host)
        self.assertEqual(result["status"], "synthesized")
        self.assertEqual(result["lesson_id"], "les_1")
        self.assertEqual(lifecycle.calls[0][0], ("use a lock",))
        self.assertEqual(guardrails.calls, ["never mutate shared state"])
        self.assertEqual(ledger.events[0]["event_type"], "REFLECTION_SYNTHESIZED")
        self.assertEqual(FakeSynthesizer.instances[0].workspace_root, self.ws)

    def test_synthesis_failure_is_reported(self) -> None:
        FakeSynthesizer.fail = True
        host = _Host()
        with patch("harness_core.config_loader.get_auto_reflect_policy", return_value={}), patch(
            "harness_core.config_loader.should_execute_background_reflection",
            return_value=(True, "ok"),
        ), patch("harness_core.cognition.reflection.ReflectionSynthesizer", FakeSynthesizer):
            result = self._call(host)
        self.assertEqual(result["status"], "error")
        self.assertIn("synthesis boom", result["error"])

    def test_ledger_failure_does_not_lose_the_lesson(self) -> None:
        host = _Host(ledger=RecordingLedger(fail=True))
        with patch("harness_core.config_loader.get_auto_reflect_policy", return_value={}), patch(
            "harness_core.config_loader.should_execute_background_reflection",
            return_value=(True, "ok"),
        ), patch("harness_core.cognition.reflection.ReflectionSynthesizer", FakeSynthesizer):
            result = self._call(host)
        self.assertEqual(result["status"], "synthesized")
