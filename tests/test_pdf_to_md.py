"""Integration tests for the local MarkItDown CLI."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pdf_to_md.py"
FIXTURES = ROOT / "tests" / "fixtures"


class TestPDFCLI(unittest.TestCase):
    def invoke(
        self, *args: str | Path, expected: int
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["uv", "run", "--quiet", str(SCRIPT), *map(str, args)],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=300,
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        if expected == 0:
            self.assertFalse(result.stderr)
            self.assertEqual(len(result.stdout.splitlines()), 1)
        else:
            self.assertFalse(result.stdout)
            self.assertEqual(len(result.stderr.splitlines()), 1)
        return result

    def test_help_ukrainian(self) -> None:
        result = subprocess.run(
            ["uv", "run", "--quiet", str(SCRIPT), "--help"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=300,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Приклади використання для AI-агентів", result.stdout)
        self.assertIn("pdf_to_md.py report.pdf", result.stdout)

    def test_text_pdf_and_overwrite_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "Звіт тест.pdf"
            shutil.copy(FIXTURES / "text.pdf", pdf)
            original = pdf.read_bytes()
            md = root / "Звіт тест.md"
            result = self.invoke(pdf, "--json", expected=0)
            report = json.loads(result.stdout)
            data = md.read_bytes()
            text = data.decode("utf-8")
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["bytes"], len(data))
            self.assertEqual(report["characters"], len(text))
            self.assertIn("Тестовий документ: 42", text)
            self.assertIn("Друга сторінка", text)
            self.assertEqual(pdf.read_bytes(), original)
            result = self.invoke(pdf, expected=2)
            self.assertIn("EXISTS", result.stderr)
            self.assertEqual(md.read_bytes(), data)
            result = self.invoke(pdf, "--force", expected=0)
            self.assertIn("символів:", result.stdout)
            self.assertIn("байтів:", result.stdout)
            self.assertEqual(md.read_bytes(), data)

    def test_scan_returns_no_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "scan.md"
            result = self.invoke(FIXTURES / "scan.pdf", "-o", output, expected=1)
            self.assertIn("NO_TEXT", result.stderr)
            self.assertIn("текст не видобуто", result.stderr)
            self.assertFalse(output.exists())

    def test_broken_pdf_does_not_fall_back_to_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad = root / "broken.pdf"
            bad.write_bytes(b"%PDF-1.7\nthis is not a PDF\n")
            result = self.invoke(bad, expected=2)
            self.assertIn("CONVERSION_FAILED", result.stderr)
            self.assertFalse(bad.with_suffix(".md").exists())

    def test_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.pdf"
            self.invoke(path, expected=2)
            self.assertFalse(path.with_suffix(".md").exists())


if __name__ == "__main__":
    unittest.main()
