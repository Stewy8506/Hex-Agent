"""Tests for ReAct ledger recording, title triggering and tool-call parsing edges."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from typing import Any

from harness_core.core.react_loop import ReActConfig, ReActLoop, ToolCallRequest

LT = "<"


def tag(name: str) -> str:
    """Build a markup tag without writing literal tag sequences in this file."""
    return f"{LT}{name}>"


TOOL = tag("tool_call")
TOOL_END = tag("/tool_call")


class RecordingLedger:
    """Ledger fake exposing only the requested methods."""

    def __init__(self, *methods: str) -> None:
        self.recorded: list[tuple[str, dict[str, Any]]] = []
        for name in methods:
            setattr(self, name, self._make(name))

    def _make(self, name: str):
        def record(**kwargs: Any) -> None:
            self.recorded.append((name, kwargs))

        return record


def _call() -> ToolCallRequest:
    return ToolCallRequest(call_id="c1", name="read_file", arguments={"path": "a.txt"})


def _loop(ledger: Any = None, **kwargs: Any) -> ReActLoop:
    return ReActLoop(model_caller=lambda messages, **kw: "ok", ledger=ledger, config=ReActConfig(), **kwargs)


class TestLedgerRecording(unittest.TestCase):
    def test_record_tool_call_uses_record_step_and_record_tool_call(self) -> None:
        ledger = RecordingLedger("record_step", "record_tool_call")
        _loop(ledger)._record_tool_call_in_ledger("tsk", 0, 0, _call())
        self.assertEqual([name for name, _ in ledger.recorded], ["record_step", "record_tool_call"])
        self.assertEqual(ledger.recorded[1][1]["tool_name"], "read_file")

    def test_record_tool_call_falls_back_to_begin_tool_call(self) -> None:
        ledger = RecordingLedger("begin_tool_call")
        _loop(ledger)._record_tool_call_in_ledger("tsk", 1, 2, _call())
        name, kwargs = ledger.recorded[0]
        self.assertEqual(name, "begin_tool_call")
        self.assertEqual(kwargs["policy_decision"], "ALLOW")
        self.assertEqual(kwargs["sequence_in_step"], 2)
        self.assertEqual(kwargs["idempotency_key"], "idem_c1")

    def test_record_tool_call_prefers_lease_decision(self) -> None:
        class LeaseManager:
            def check_lease(self, tool, args, task_id=None, session_id=None):
                return True, "lease_1"

        ledger = RecordingLedger("begin_tool_call")
        _loop(ledger, approval_lease_manager=LeaseManager())._record_tool_call_in_ledger("tsk", 0, 0, _call())
        self.assertEqual(ledger.recorded[0][1]["policy_decision"], "LEASE_APPROVED")

    def test_record_tool_call_without_ledger_is_a_noop(self) -> None:
        _loop(None)._record_tool_call_in_ledger("tsk", 0, 0, _call())

    def test_moa_records_step_and_event(self) -> None:
        ledger = RecordingLedger("record_step", "record_event")
        moa_result = SimpleNamespace(
            aggregator_model="agg-model",
            proposer_outputs=["a", "b"],
            total_tokens=10,
            total_latency_ms=1.5,
            fallback_used=False,
        )
        _loop(ledger)._record_moa_in_ledger("tsk", 0, moa_result)
        names = [name for name, _ in ledger.recorded]
        self.assertIn("record_event", names)
        event = next(kwargs for name, kwargs in ledger.recorded if name == "record_event")
        self.assertEqual(event["event_type"], "MOA_SYNTHESIS_COMPLETED")
        self.assertEqual(event["payload"]["proposers_count"], 2)

    def test_moa_falls_back_to_record_task_event(self) -> None:
        ledger = RecordingLedger("record_step", "record_task_event")
        moa_result = SimpleNamespace(
            aggregator_model="agg", proposer_outputs=[], total_tokens=0, total_latency_ms=0.0, fallback_used=True
        )
        _loop(ledger)._record_moa_in_ledger("tsk", 0, moa_result)
        self.assertEqual([name for name, _ in ledger.recorded], ["record_step", "record_task_event"])


class TestTitleTrigger(unittest.TestCase):
    class Synth:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def synthesize_async(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    def test_triggers_only_on_first_turn(self) -> None:
        synth = self.Synth()
        loop = _loop(RecordingLedger(), title_synthesizer=synth)
        loop._trigger_title_synthesis_if_first_turn(1, "tsk_1", "prompt text")
        self.assertEqual(len(synth.calls), 1)
        self.assertEqual(synth.calls[0]["task_id"], "tsk_1")
        loop._trigger_title_synthesis_if_first_turn(2, "tsk_1", "prompt text")
        self.assertEqual(len(synth.calls), 1)

    def test_synthesizer_failure_is_swallowed(self) -> None:
        class Broken:
            def synthesize_async(self, **kwargs: Any) -> None:
                raise RuntimeError("boom")

        _loop(RecordingLedger(), title_synthesizer=Broken())._trigger_title_synthesis_if_first_turn(1, "t", "p")


class TestParseToolCallsEdges(unittest.TestCase):
    def test_xml_tag_with_name_attribute(self) -> None:
        opening = TOOL[:-1] + ' name="read_file">'
        _, calls = ReActLoop.parse_tool_calls(f"{opening}{json.dumps({'path': 'a.txt'})}{TOOL_END}")
        self.assertEqual(calls[0].name, "read_file")
        self.assertEqual(calls[0].arguments, {"path": "a.txt"})

    def test_xml_nested_name_and_arguments(self) -> None:
        name_tag = tag("name")
        args_tag = tag("arguments")
        _, calls = ReActLoop.parse_tool_calls(f"{TOOL}{name_tag}grep{tag('/name')}{args_tag}{json.dumps({'pattern': 'x'})}{tag('/arguments')}{TOOL_END}")
        self.assertEqual(calls[0].name, "grep")
        self.assertEqual(calls[0].arguments, {"pattern": "x"})

    def test_dict_tool_calls_with_string_arguments(self) -> None:
        response = {"tool_calls": [{"function": {"name": "run", "arguments": json.dumps({"cmd": "ls"})}}]}
        _, calls = ReActLoop.parse_tool_calls(response)
        self.assertEqual(calls[0].name, "run")
        self.assertEqual(calls[0].arguments, {"cmd": "ls"})

    def test_dict_tool_calls_invalid_json_kept_raw(self) -> None:
        response = {"tool_calls": [{"name": "run", "arguments": "{not json"}]}
        _, calls = ReActLoop.parse_tool_calls(response)
        self.assertEqual(calls[0].arguments, {"raw": "{not json"})

    def test_provider_object_tool_calls(self) -> None:
        response = SimpleNamespace(
            tool_calls=[{"function": {"name": "hover", "arguments": {"line": 1}}}], content=""
        )
        _, calls = ReActLoop.parse_tool_calls(response)
        self.assertEqual(calls[0].name, "hover")
        self.assertEqual(calls[0].arguments, {"line": 1})

    def test_direct_single_tool_dict(self) -> None:
        _, calls = ReActLoop.parse_tool_calls({"name": "read_file", "args": {"path": "x"}})
        self.assertEqual(calls[0].name, "read_file")
        self.assertEqual(calls[0].arguments, {"path": "x"})

    def test_malformed_xml_body_yields_nothing(self) -> None:
        _, calls = ReActLoop.parse_tool_calls(f"{TOOL}{{broken{TOOL_END}")
        self.assertEqual(calls, [])
