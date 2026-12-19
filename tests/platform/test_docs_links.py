"""Tests for the docs link checker."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.check_docs_links import check, links_in


class TestDocsLinks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_resolves_and_reports_broken_links(self) -> None:
        self._write("docs/target.md", "# target\n")
        page = self._write(
            "docs/page.md",
            "[ok](target.md)\n[bad](missing.md)\n[web](https://example.com)\n[anchor](#section)\n",
        )
        problems = check([page])
        self.assertEqual(len(problems), 1)
        self.assertIn("missing.md", problems[0])

    def test_code_fences_are_skipped(self) -> None:
        page = self._write("docs/page.md", "```\n[fake](missing.md)\n```\n[real](missing.md)\n")
        self.assertEqual([target for _, target in links_in(page)], ["missing.md"])

    def test_containment_flags_links_leaving_docs(self) -> None:
        self._write("README.md", "# root\n")
        page = self._write("docs/page.md", "[root](../README.md)\n")
        self.assertEqual(check([page]), [])  # resolves on disk
        problems = check([page], (self.root / "docs").resolve())
        self.assertEqual(len(problems), 1)
        self.assertIn("leaves", problems[0])


def test_main_json_and_failure_exit(tmp_path, monkeypatch, capsys) -> None:
    import json

    from scripts import check_docs_links

    monkeypatch.setattr(check_docs_links, "ROOT", tmp_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "page.md").write_text("[bad](missing.md)\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# root\n", encoding="utf-8")

    assert check_docs_links.main(["--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["problems"]
