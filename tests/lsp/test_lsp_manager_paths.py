"""Tests for the remaining LSP manager paths (errors, formatting, lifecycle)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from harness_core.lsp.manager import LSPManager
from harness_core.lsp.registry import LanguageServerRegistry, LanguageServerSpec

from tests.lsp.test_lsp_client import MOCK_LSP_SERVER_CODE


def _registry(*, resolvable: bool) -> LanguageServerRegistry:
    spec = LanguageServerSpec(
        language_id="python",
        server_name="mock-py",
        binary_candidates=[sys.executable if resolvable else "definitely-not-a-real-lsp-binary"],
        default_args=["-u", "-c", MOCK_LSP_SERVER_CODE] if resolvable else [],
        file_extensions=(".py",),
        priority=200,
    )
    registry = LanguageServerRegistry(include_defaults=False)
    registry.register_server(spec)
    return registry


class TestLSPManagerPaths(unittest.TestCase):
    def test_every_query_degrades_without_a_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "demo.py"
            target.write_text("x = 1\n", encoding="utf-8")
            with LSPManager(workspace_root=tmp, registry=_registry(resolvable=False)) as manager:
                self.assertIsNone(manager.get_client_for_file(target, auto_start=True))
                self.assertEqual(manager.get_definition(target, 1, 1), [])
                self.assertEqual(manager.get_references(target, 1, 1), [])
                self.assertIsNone(manager.get_hover(target, 1, 1))
                self.assertEqual(manager.code_action(target, 1, 1), [])
                self.assertEqual(manager.rename(target, 1, 1, "renamed"), {})
                self.assertEqual(manager.code_lens(target), [])

    def test_queries_format_one_based_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "demo.py"
            target.write_text("x = 1\n", encoding="utf-8")
            with LSPManager(workspace_root=tmp, registry=_registry(resolvable=True)) as manager:
                self.assertTrue(manager.get_client_for_file(target, auto_start=True))
                # The mock server reports line 5, character 4 (0-based) for definitions.
                definitions = manager.get_definition(target, 6, 5)
                self.assertTrue(definitions)
                self.assertEqual(definitions[0]["line"], 6)
                self.assertEqual(definitions[0]["character"], 5)

                references = manager.get_references(target, 16, 11)
                self.assertIsInstance(references, list)
                hover = manager.get_hover(target, 1, 1)
                self.assertTrue(hover is None or isinstance(hover, (str, dict)))

    def test_two_files_share_one_client_and_close_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "a.py"
            second = Path(tmp) / "b.py"
            for path in (first, second):
                path.write_text("x = 1\n", encoding="utf-8")
            manager = LSPManager(workspace_root=tmp, registry=_registry(resolvable=True))
            try:
                client_a = manager.get_client_for_file(first, auto_start=True)
                client_b = manager.get_client_for_file(second, auto_start=True)
                self.assertIs(client_a, client_b)
                self.assertEqual(manager.active_languages, ["python"])
            finally:
                manager.close_all()
                manager.close_all()
            self.assertEqual(manager.active_languages, [])
