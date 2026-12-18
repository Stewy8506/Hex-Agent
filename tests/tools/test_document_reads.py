"""Tests for document extraction in read_file (PDF via pypdf, DOCX via stdlib)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from harness_core.tools.filesystem import FileToolsMixin

PYPDF_AVAILABLE = importlib.util.find_spec("pypdf") is not None


def build_pdf(text: str) -> bytes:
    """A minimal single-page PDF with a correct xref table."""
    stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    return bytes(out)


class _Tools(FileToolsMixin):
    def _resolve_confined_path(self, workspace_dir: Path, user_path: str) -> Path:
        return (Path(workspace_dir) / user_path).resolve()


class TestDocumentReads(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.tools = _Tools()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @unittest.skipUnless(PYPDF_AVAILABLE, "pypdf not installed (documents extra)")
    def test_pdf_text_is_extracted(self) -> None:
        (self.workspace / "doc.pdf").write_bytes(build_pdf("Hello HEX PDF"))
        result = self.tools._tool_read_file(self.workspace, {"path": "doc.pdf"})
        self.assertIn("Hello HEX PDF", result["content"])
        self.assertIn("--- page 1 ---", result["content"])

    def test_docx_text_is_extracted(self) -> None:
        docx = self.workspace / "doc.docx"
        with zipfile.ZipFile(docx, "w") as bundle:
            bundle.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>Hello DOCX</w:t></w:r></w:p></w:body></w:document>",
            )
        result = self.tools._tool_read_file(self.workspace, {"path": "doc.docx"})
        self.assertIn("Hello DOCX", result["content"])

    def test_pdf_without_extra_reports_actionable_error(self) -> None:
        (self.workspace / "doc.pdf").write_bytes(build_pdf("x"))
        with patch.dict(sys.modules, {"pypdf": None}):
            with self.assertRaises(RuntimeError) as ctx:
                self.tools._tool_read_file(self.workspace, {"path": "doc.pdf"})
        self.assertIn("documents", str(ctx.exception))

    def test_plain_text_still_reads(self) -> None:
        (self.workspace / "notes.txt").write_text("plain text", encoding="utf-8")
        result = self.tools._tool_read_file(self.workspace, {"path": "notes.txt"})
        self.assertEqual(result["content"], "plain text")
