"""Edge cases of the filesystem patch engine (position drift, fallbacks, CRLF)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness_core.tools.filesystem import FileToolsMixin


class _Tools(FileToolsMixin):
    def _resolve_confined_path(self, workspace_dir: Path, user_path: str) -> Path:
        return (Path(workspace_dir) / user_path).resolve()


class TestPatchEngineEdges(unittest.TestCase):
    def test_hunk_applies_when_header_index_is_off(self) -> None:
        original = "line1\nline2\nline3\nline4\nline5\n"
        diff = "--- a/file.txt\n+++ b/file.txt\n@@ -1,3 +1,3 @@\n line3\n-line4\n+LINE4\n line5\n"
        ok, result, error = _Tools._apply_unified_diff(original, diff)
        self.assertTrue(ok, error)
        self.assertIn("LINE4", result)
        self.assertIn("line1", result)

    def test_string_fallback_when_chunk_is_far_from_header(self) -> None:
        filler = "".join(f"filler{i}\n" for i in range(40))
        original = filler + "target-old\nnext\n"
        diff = "--- a/file.txt\n+++ b/file.txt\n@@ -1,2 +1,2 @@\n target-old\n-next\n+next-new\n"
        ok, result, error = _Tools._apply_unified_diff(original, diff)
        self.assertTrue(ok, error)
        self.assertIn("target-old", result)
        self.assertIn("next-new", result)

    def test_mismatched_hunk_reports_an_error(self) -> None:
        original = "alpha\nbeta\n"
        diff = "--- a/file.txt\n+++ b/file.txt\n@@ -1,2 +1,2 @@\n gamma\n-delta\n+DELTA\n"
        ok, result, error = _Tools._apply_unified_diff(original, diff)
        self.assertFalse(ok)
        self.assertEqual(result, original)
        self.assertIn("does not match", error)

    def test_patch_tool_handles_crlf_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            target = workspace / "file.txt"
            target.write_bytes(b"first\r\nsecond\r\nthird\r\n")
            result = _Tools()._tool_patch(
                workspace,
                {"path": "file.txt", "find": "first\nsecond", "replace": "FIRST\nSECOND"},
            )
            self.assertTrue(result.get("ok"), result)
            content = target.read_text(encoding="utf-8")
            self.assertIn("FIRST", content)
            self.assertIn("SECOND", content)
            self.assertIn("third", content)
