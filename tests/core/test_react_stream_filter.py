"""Unit tests for the streaming ReAct filter (think/tool-call demultiplexing)."""

from __future__ import annotations

import unittest

from harness_core.core.react_runner import _ReActStreamFilter

LT = "<"


def tag(name: str) -> str:
    """Build a markup tag without writing literal tag sequences in this file."""
    return f"{LT}{name}>"


THINK = tag("think")
THINK_END = tag("/think")
THOUGHT = tag("thought")
THOUGHT_END = tag("/thought")
TOOL = tag("tool_call")
TOOL_END = tag("/tool_call")
FINISH = tag("finish")
FINISH_END = tag("/finish")


def _run(chunks: list[str]) -> tuple[str, _ReActStreamFilter]:
    emitted: list[str] = []
    stream_filter = _ReActStreamFilter(emitted.append)
    for chunk in chunks:
        stream_filter.feed(chunk)
    stream_filter.flush()
    return "".join(emitted), stream_filter


class TestReActStreamFilter(unittest.TestCase):
    def test_plain_text_passthrough(self) -> None:
        text, stream_filter = _run(["hello", " world"])
        self.assertEqual(text, "hello world")
        self.assertTrue(stream_filter.plain_emitted)
        self.assertFalse(stream_filter.saw_think)

    def test_empty_chunks_are_ignored(self) -> None:
        text, _ = _run(["", "", "x"])
        self.assertEqual(text, "x")

    def test_think_block_is_wrapped(self) -> None:
        text, stream_filter = _run([f"before {THINK}reasoning{THINK_END} after"])
        self.assertIn("reasoning", text)
        self.assertTrue(text.endswith(" after"))
        self.assertTrue(stream_filter.saw_think)

    def test_thought_tag_is_also_think_mode(self) -> None:
        text, stream_filter = _run([f"{THOUGHT}hm{THOUGHT_END}tail"])
        self.assertIn("hm", text)
        self.assertTrue(text.endswith("tail"))
        self.assertTrue(stream_filter.saw_think)

    def test_tool_call_block_is_suppressed(self) -> None:
        payload = '{"name": "x"}'
        text, _ = _run([f"a {TOOL}{payload}{TOOL_END} b"])
        self.assertNotIn("name", text)
        self.assertTrue(text.startswith("a "))
        self.assertTrue(text.endswith(" b"))

    def test_tool_call_split_across_chunks(self) -> None:
        text, _ = _run([f"{LT}tool_", "call>junk", f" more junk{TOOL_END}done"])
        self.assertEqual(text, "done")

    def test_unterminated_tool_call_stays_suppressed(self) -> None:
        text, _ = _run([f"{TOOL}never closed"])
        self.assertEqual(text, "")

    def test_partial_tag_prefix_is_held_back(self) -> None:
        text, _ = _run(["hello " + LT + "thi", f"nk>deep{THINK_END}tail"])
        self.assertTrue(text.startswith("hello "))
        self.assertIn("deep", text)
        self.assertTrue(text.endswith("tail"))

    def test_flush_emits_held_prefix(self) -> None:
        text, _ = _run(["a " + LT])
        self.assertEqual(text, "a " + LT)

    def test_flush_emits_unterminated_think(self) -> None:
        text, stream_filter = _run([f"x {THINK}partial"])
        self.assertIn("partial", text)
        self.assertTrue(stream_filter.saw_think)

    def test_finish_tags_are_stripped(self) -> None:
        text, _ = _run([f"{FINISH}done{FINISH_END}"])
        self.assertEqual(text, "done")

    def test_finish_split_across_chunks(self) -> None:
        text, _ = _run([f"{LT}fin", f"ish>answer{LT}/fin", "ish>"])
        self.assertEqual(text, "answer")

    def test_multiple_think_blocks(self) -> None:
        text, _ = _run([f"a {THINK}one{THINK_END}b {THINK}two{THINK_END}c"])
        self.assertIn("one", text)
        self.assertIn("two", text)
        self.assertTrue(text.endswith("c"))

    def test_text_injected_after_tool_call(self) -> None:
        text, _ = _run([f"{TOOL}junk{TOOL_END} after tool"])
        self.assertEqual(text, " after tool")
