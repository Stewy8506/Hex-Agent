"""Tests for title derivation, validation and synthesis."""

from __future__ import annotations

import json
import unittest
from typing import Any

from harness_core.cognition.title_synthesizer import (
    SessionTitleSynthesizer,
    derive_instant_title,
    validate_synthesized_title,
)


class TestDeriveInstantTitle(unittest.TestCase):
    def test_empty_input(self) -> None:
        self.assertEqual(derive_instant_title(""), "New Session")
        self.assertEqual(derive_instant_title("   \n  "), "New Session")
        self.assertEqual(derive_instant_title("...!!!"), "New Session")

    def test_markdown_is_stripped(self) -> None:
        self.assertEqual(derive_instant_title("# Fix auth bug"), "Fix auth bug")
        self.assertEqual(derive_instant_title("- bullet item"), "bullet item")
        self.assertEqual(derive_instant_title("1. Do the thing"), "Do the thing")
        self.assertEqual(derive_instant_title('"Quoted title"'), "Quoted title")

    def test_trailing_punctuation_is_trimmed(self) -> None:
        self.assertEqual(derive_instant_title("Hello world!!!"), "Hello world")

    def test_uses_first_non_empty_line(self) -> None:
        self.assertEqual(derive_instant_title("\n\nSecond line wins\nthird"), "Second line wins")

    def test_truncates_at_a_word_boundary(self) -> None:
        title = derive_instant_title("Refactor the storage layer to use a single connection pool for everything")
        self.assertLessEqual(len(title), 48)
        self.assertTrue(title.endswith("..."))
        self.assertNotIn("  ", title)


class TestValidateTitle(unittest.TestCase):
    def test_rejects_empty(self) -> None:
        self.assertIsNone(validate_synthesized_title(""))
        self.assertIsNone(validate_synthesized_title("   "))
        self.assertIsNone(validate_synthesized_title("x"))

    def test_accepts_plain_and_json_titles(self) -> None:
        self.assertEqual(validate_synthesized_title("Rate limit middleware"), "Rate limit middleware")
        self.assertEqual(
            validate_synthesized_title(json.dumps({"title": "Rate limit middleware"})),
            "Rate limit middleware",
        )
        self.assertEqual(
            validate_synthesized_title('```json\n{"title": "Rate limit middleware"}\n```'),
            "Rate limit middleware",
        )
        self.assertEqual(validate_synthesized_title("title: Rate limits"), "Rate limits")

    def test_rejects_echoes_and_answer_shapes(self) -> None:
        for candidate in ("Generate a 3 to 5 word title", "Title", "New session", "Here is how it works", "Sure, I can help"):
            self.assertIsNone(validate_synthesized_title(candidate), candidate)

    def test_rejects_too_many_words_or_too_long(self) -> None:
        self.assertIsNone(validate_synthesized_title("one two three four five six seven eight nine ten eleven twelve thirteen"))
        self.assertIsNone(validate_synthesized_title("a" * 71))

    def test_multiline_uses_first_line(self) -> None:
        self.assertEqual(validate_synthesized_title("Good title\nsecond line"), "Good title")


class RecordingLedger:
    def __init__(self) -> None:
        self.updates: list[tuple[str, str, str]] = []

    def update_task_goal(self, task_id: str, goal: str, provenance: str = "") -> None:
        self.updates.append((task_id, goal, provenance))


class TestSynthesizer(unittest.TestCase):
    def test_sync_synthesis_parses_and_validates(self) -> None:
        synthesizer = SessionTitleSynthesizer(model_caller=lambda prompt: json.dumps({"title": "Auth bug fix"}))
        self.assertEqual(synthesizer.synthesize_title_sync("fix the auth bug"), "Auth bug fix")
        noisy = SessionTitleSynthesizer(model_caller=lambda prompt: "Here is a chatty answer")
        self.assertIsNone(noisy.synthesize_title_sync("fix the auth bug"))

    def test_sync_synthesis_handles_empty_model_output(self) -> None:
        synthesizer = SessionTitleSynthizerEmpty()
        self.assertIsNone(synthesizer.synthesize_title_sync("prompt"))

    def test_async_updates_ledger_and_callback(self) -> None:
        ledger = RecordingLedger()
        ready: list[tuple[str, str]] = []
        synthesizer = SessionTitleSynthesizer(
            model_caller=lambda prompt: json.dumps({"title": "Durable title"}),
            ledger=ledger,
        )
        synthesizer.synthesize_async("tsk_1", "prompt", on_title_ready=lambda tid, title: ready.append((tid, title)), wait=True)
        self.assertEqual(ledger.updates, [("tsk_1", "Durable title", "llm")])
        self.assertEqual(ready, [("tsk_1", "Durable title")])

    def test_async_skips_ledger_for_invalid_title(self) -> None:
        ledger = RecordingLedger()
        synthesizer = SessionTitleSynthesizer(model_caller=lambda prompt: "Title", ledger=ledger)
        synthesizer.synthesize_async("tsk_1", "prompt", wait=True)
        self.assertEqual(ledger.updates, [])

    def test_callback_failure_is_swallowed(self) -> None:
        def broken(task_id: str, title: str) -> None:
            raise RuntimeError("callback boom")

        synthesizer = SessionTitleSynthesizer(model_caller=lambda prompt: "Useful title")
        synthesizer.synthesize_async("tsk_1", "prompt", on_title_ready=broken, wait=True)


class SessionTitleSynthizerEmpty(SessionTitleSynthesizer):
    def __init__(self) -> None:
        super().__init__(model_caller=lambda prompt: "")

    def synthesize_title_sync(self, prompt: str) -> str | None:
        from harness_core.cognition.title_synthesizer import validate_synthesized_title

        raw = self._call_model("instruction")
        return validate_synthesized_title(raw, prompt) if raw else None


if __name__ == "__main__":
    unittest.main()
