"""Tests for conversation-history windowing, formatting and message conversion."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from harness_core.core.history_window import (
    _conversation_history_to_initial_messages,
    _extract_react_evidence,
    _goal_requires_action,
    _needs_workspace_scan,
    _observation_indicates_failure,
    _promotion_target_for,
    _slice_recent_turns,
    format_conversation_history,
)


class TestHistoryHelpers(unittest.TestCase):
    def test_needs_workspace_scan(self) -> None:
        self.assertFalse(_needs_workspace_scan(""))
        self.assertFalse(_needs_workspace_scan("explain the theory of relativity"))
        self.assertTrue(_needs_workspace_scan("fix the bug in storage/db.py"))
        self.assertTrue(_needs_workspace_scan("refactor the module"))
        self.assertFalse(_needs_workspace_scan("hello there"))

    def test_goal_requires_action(self) -> None:
        self.assertTrue(_goal_requires_action("implement rate limiting"))
        self.assertTrue(_goal_requires_action("Please update the docs"))
        self.assertFalse(_goal_requires_action("what is a monad?"))

    def test_observation_indicates_failure(self) -> None:
        cases = {
            "": False,
            "plain output": False,
            '{"ok": false}': True,
            '{"exit_code": 1}': True,
            '{"exit_code": 0}': False,
            '{"ok": true, "exit_code": 0}': False,
            '{"timed_out": true}': True,
            '{"violation_detected": true}': True,
            '{"ok": false': True,  # malformed JSON still flags via the text scan
            '"exit_code": 2': True,
        }
        for text, expected in cases.items():
            self.assertEqual(_observation_indicates_failure(text), expected, text)

    def test_promotion_target_for(self) -> None:
        self.assertEqual(_promotion_target_for({"action": "flag_for_skill"}), "skill")
        self.assertEqual(_promotion_target_for({"target": "SKILL"}), "skill")
        self.assertEqual(_promotion_target_for({"action": "promote"}), "memory")
        self.assertEqual(_promotion_target_for({}), "memory")


class TestReactEvidence(unittest.TestCase):
    def _turn(self, calls, results):
        return SimpleNamespace(tool_calls=calls, tool_results=results)

    def test_collects_patches_and_error_traces(self) -> None:
        turn = self._turn(
            [SimpleNamespace(call_id="c1", name="write_file", arguments={"path": "a.py", "content": "print(1)"})],
            [
                SimpleNamespace(call_id="c1", is_error=False, name="write_file", output="ok"),
                SimpleNamespace(call_id="c2", is_error=True, name="run_command", output="boom"),
            ],
        )
        evidence = _extract_react_evidence([turn])
        self.assertEqual(evidence["modified_files"], ["a.py"])
        self.assertEqual(evidence["final_patch"], "print(1)")
        self.assertEqual(evidence["error_traces"], ["run_command: boom"])

    def test_failed_write_is_not_counted(self) -> None:
        turn = self._turn(
            [SimpleNamespace(call_id="c1", name="write_file", arguments={"path": "a.py", "content": "x"})],
            [SimpleNamespace(call_id="c1", is_error=True, name="write_file", output="denied")],
        )
        evidence = _extract_react_evidence([turn])
        self.assertEqual(evidence["modified_files"], [])

    def test_error_traces_are_capped_and_empty_skipped(self) -> None:
        results = [
            SimpleNamespace(call_id=f"c{i}", is_error=True, name="tool", output=f"error {i}")
            for i in range(8)
        ] + [SimpleNamespace(call_id="empty", is_error=True, name="tool", output="  ")]
        evidence = _extract_react_evidence([self._turn([], results)])
        self.assertEqual(len(evidence["error_traces"]), 5)

    def test_duplicate_paths_are_deduped(self) -> None:
        turns = [
            self._turn(
                [SimpleNamespace(call_id="c1", name="write_file", arguments={"path": "a.py", "content": "one"})],
                [],
            ),
            self._turn(
                [SimpleNamespace(call_id="c2", name="write_file", arguments={"path": "a.py", "content": "two"})],
                [],
            ),
        ]
        evidence = _extract_react_evidence(turns)
        self.assertEqual(evidence["modified_files"], ["a.py"])
        self.assertEqual(evidence["final_patch"], "two")


class TestTurnSlicing(unittest.TestCase):
    def test_limit_counts_logical_turns(self) -> None:
        history = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "content": "t1", "tool_call_id": "c1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ]
        self.assertEqual(
            [entry["content"] for entry in _slice_recent_turns(history, 1)], ["u2", "a2"]
        )
        self.assertEqual(len(_slice_recent_turns(history, 2)), 6)

    def test_zero_limit_and_non_dict_entries(self) -> None:
        self.assertEqual(_slice_recent_turns([{"role": "user"}], 0), [])
        history = [{"role": "user", "content": "u"}, "raw-entry", {"role": "assistant", "content": "a"}]
        sliced = _slice_recent_turns(history, 2)
        self.assertEqual(sliced, [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}])


class TestFormatting(unittest.TestCase):
    def test_renders_tool_and_reasoning_rows(self) -> None:
        history = [
            {"role": "user", "content": "do it"},
            {"role": "reasoning", "content": "thinking"},
            {"role": "tool", "content": "tool output", "tool": "grep", "status": "complete"},
            {"role": "assistant", "content": "done"},
        ]
        rendered = format_conversation_history(history)
        self.assertTrue(rendered.startswith("Conversation so far:"))
        self.assertIn("Tool grep (complete): tool output", rendered)
        self.assertIn("Reasoning: thinking", rendered)
        self.assertIn("Assistant: done", rendered)

    def test_empty_history_renders_empty(self) -> None:
        self.assertEqual(format_conversation_history([]), "")


class TestInitialMessages(unittest.TestCase):
    def test_paired_native_tool_exchange_is_preserved(self) -> None:
        history = [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "read_file"}}]},
            {"role": "tool", "content": "file body", "tool_call_id": "c1", "name": "read_file"},
        ]
        messages = _conversation_history_to_initial_messages(history)
        self.assertEqual(messages[0]["role"], "assistant")
        self.assertTrue(messages[0]["tool_calls"])
        self.assertEqual(messages[1], {"role": "tool", "tool_call_id": "c1", "content": "file body", "name": "read_file"})

    def test_orphan_tool_row_becomes_a_note(self) -> None:
        history = [
            {"role": "tool", "content": "orphan output", "tool": "grep"},
            {"role": "assistant", "content": "answer"},
        ]
        messages = _conversation_history_to_initial_messages(history)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0]["content"].startswith("Prior turn activity:"))
        self.assertIn("Tool grep (complete): orphan output", messages[0]["content"])
        self.assertTrue(messages[0]["content"].endswith("answer"))

    def test_trailing_notes_flush_standalone(self) -> None:
        messages = _conversation_history_to_initial_messages([{"role": "reasoning", "content": "late"}])
        self.assertEqual(messages, [{"role": "assistant", "content": "Prior turn activity:\n- Reasoning: late"}])

    def test_legacy_entry_form(self) -> None:
        history = [
            {
                "prompt": "p",
                "response": "r",
                "reasoning": "why",
                "tool_calls": [{"tool": "grep", "payload": {"x": 1}, "event": "complete"}],
            }
        ]
        messages = _conversation_history_to_initial_messages(history)
        self.assertEqual(messages[0], {"role": "user", "content": "p"})
        self.assertTrue(messages[1]["content"].startswith("Prior turn activity:"))
        self.assertIn("Tool grep (complete)", messages[1]["content"])
        self.assertIn("Reasoning: why", messages[1]["content"])
        self.assertTrue(messages[1]["content"].endswith("r"))

    def test_system_role_is_preserved(self) -> None:
        messages = _conversation_history_to_initial_messages([{"role": "system", "content": "rules"}])
        self.assertEqual(messages, [{"role": "system", "content": "rules"}])
