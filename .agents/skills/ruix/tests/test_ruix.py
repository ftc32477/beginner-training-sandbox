#!/usr/bin/env python3
"""Ruix 离线单元测试与 CLI 冒烟测试。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import analyzer  # noqa: E402
import converter  # noqa: E402
import ruix  # noqa: E402
import verifier  # noqa: E402

PY = sys.executable
CLI = str(SCRIPTS / "ruix.py")


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PY, CLI, *args], capture_output=True, text=True, timeout=60
    )


class TextTests(unittest.TestCase):
    def test_normalize_text(self) -> None:
        self.assertEqual(verifier.normalize_text("Ａ B\nC\u00ad"), "abc")
        self.assertEqual(verifier.normalize_text(None), "")

    def test_similarity_identical(self) -> None:
        metrics = verifier.text_similarity("你好，Ruix 排版！", "你好， Ruix 排版！")
        self.assertEqual(metrics["similarity"], 1.0)
        self.assertEqual(metrics["recall"], 1.0)
        self.assertEqual(metrics["precision"], 1.0)
        self.assertGreater(metrics["pdf_chars"], 0)

    def test_similarity_missing(self) -> None:
        metrics = verifier.text_similarity("你好世界", "你好")
        self.assertAlmostEqual(metrics["recall"], 0.5, places=3)
        self.assertAlmostEqual(metrics["precision"], 1.0, places=3)
        self.assertGreater(metrics["similarity"], 0.6)

    def test_similarity_empty(self) -> None:
        metrics = verifier.text_similarity("", "")
        self.assertEqual(metrics["similarity"], 1.0)
        metrics = verifier.text_similarity("abc", "")
        self.assertEqual(metrics["recall"], 0.0)


class FontAndValidationTests(unittest.TestCase):
    def test_strip_subset(self) -> None:
        self.assertEqual(analyzer.strip_subset("ABCDEF+SimSun"), "SimSun")
        self.assertEqual(analyzer.strip_subset("NotoSansCJK"), "NotoSansCJK")
        self.assertEqual(analyzer.strip_subset(None), "")

    def test_parse_font_map(self) -> None:
        mapping = converter.parse_font_map(["SimSun=SimSun", "Arial=Liberation Sans"])
        self.assertEqual(mapping["SimSun"], "SimSun")
        self.assertEqual(mapping["Arial"], "Liberation Sans")
        with self.assertRaises(analyzer.RuixError):
            converter.parse_font_map(["broken"])

    def test_convert_rejects_same_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "sample.pdf"
            pdf.write_bytes(b"%PDF-1.4\n")
            with self.assertRaises(analyzer.RuixError):
                converter.convert_pdf(pdf, pdf)

    def test_convert_rejects_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "sample.pdf"
            out = Path(tmp) / "out.docx"
            pdf.write_bytes(b"%PDF-1.4\n")
            out.write_bytes(b"existing")
            with self.assertRaises(analyzer.RuixError):
                converter.convert_pdf(pdf, out)

    def test_verify_rejects_missing_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.pdf"
            docx = Path(tmp) / "out.docx"
            docx.write_bytes(b"")
            with self.assertRaises(analyzer.RuixError):
                verifier.verify(missing, docx)


class CliTests(unittest.TestCase):
    def test_root_help(self) -> None:
        proc = _run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("ruix", proc.stdout.lower())
        self.assertIn("analyze", proc.stdout)
        self.assertIn("verify", proc.stdout)

    def test_subcommand_help(self) -> None:
        for command in ("doctor", "analyze", "convert", "verify", "run"):
            proc = _run_cli(command, "--help")
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn(command, proc.stdout)

    def test_doctor_json(self) -> None:
        proc = _run_cli("doctor")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("python", data)
        self.assertIn("modules", data)
        self.assertIn("tools", data)


@unittest.skipUnless(analyzer.has_module("fitz") and analyzer.has_module("docx"), "需要 PyMuPDF 与 python-docx")
class IntegrationTests(unittest.TestCase):
    def test_analyze_and_verify_simple_document(self) -> None:
        import fitz  # type: ignore
        from docx import Document  # type: ignore
        from docx.shared import Pt  # type: ignore

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "sample.pdf"
            docx_path = Path(tmp) / "sample.docx"
            text = "Ruix 排版验收测试 Hello 123"
            doc = fitz.open()
            page = doc.new_page(width=595, height=842)
            page.insert_text((72, 100), text, fontsize=12)
            doc.save(str(pdf_path))
            doc.close()

            analysis = analyzer.analyze_pdf(pdf_path)
            self.assertEqual(analysis["summary"]["page_count"], 1)
            self.assertGreater(analysis["summary"]["total_chars"], 0)

            document = Document()
            section = document.sections[0]
            section.page_width = Pt(595)
            section.page_height = Pt(842)
            document.add_paragraph(text)
            document.save(str(docx_path))

            report = verifier.verify(pdf_path, docx_path, render=False)
            self.assertEqual(report["text"]["recall"], 1.0)
            self.assertEqual(report["text"]["precision"], 1.0)
            self.assertEqual(report["status"], "review")
            self.assertFalse(report["visual_checked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
