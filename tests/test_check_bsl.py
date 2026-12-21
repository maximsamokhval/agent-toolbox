"""Integration tests for the public BSL CLI; fixtures are synthetic."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_bsl.py"
FIXTURES = ROOT / "tests" / "fixtures"


class TestBSLCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # An explicit, trusted JAR makes test runs independent of upstream releases.
        jar = os.environ.get("BSL_TEST_JAR")
        if jar:
            cls.engine_options = ["--jar", str(Path(jar).resolve()), "--no-install"]
        else:
            cache = ROOT / ".cache" / "bsl"
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                shutil.copy(FIXTURES / "format.bsl", root / "Module.bsl")
                bootstrap = cls.invoke("check", root, "--cache-dir", cache)
                if bootstrap.returncode not in (0, 1):
                    raise RuntimeError(f"BSL engine unavailable: {bootstrap.stderr}")
            cls.engine_options = ["--cache-dir", str(cache), "--no-install"]

    @staticmethod
    def invoke(*args: str | Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["uv", "run", "--quiet", str(SCRIPT), *map(str, args)],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=360,
            check=False,
        )

    def run_tool(self, *args: str | Path, expected: int) -> str:
        result = self.invoke(*args, *self.engine_options)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        if expected == 2:
            self.assertFalse(result.stdout)
            self.assertTrue(result.stderr.startswith("ERR:"))
        else:
            self.assertFalse(result.stderr)
        return result.stdout

    def test_help(self) -> None:
        result = self.invoke("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Приклади використання для AI-агентів", result.stdout)
        self.assertIn("check_bsl.py check src", result.stdout)
        self.assertIn("check_bsl.py format src/Module.bsl", result.stdout)

    def test_check_detects_error_without_modifying_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Модуль.bsl"
            shutil.copy(FIXTURES / "invalid.bsl", source)
            before = source.read_bytes()
            output = self.run_tool("check", root, expected=1)
            self.assertIn("ParseError", output)
            self.assertIn("Модуль.bsl:2:", output)
            self.assertEqual(source.read_bytes(), before)

    def test_diagnostics_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Zoo.bsl"
            shutil.copy(FIXTURES / "diagnostic_zoo.bsl", source)
            before = source.read_bytes()
            output = self.run_tool(
                "check", root, "--level", "Hint", "--max-findings", "3", expected=1
            )
            self.assertIn("показано: 3", output)
            self.assertIn("приховано:", output)
            self.assertEqual(len(output.splitlines()), 4)
            self.assertEqual(source.read_bytes(), before)

    def test_format_single_file_and_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Модуль один.bsl"
            other = root / "Другой модуль.bsl"
            shutil.copy(FIXTURES / "format.bsl", source)
            shutil.copy(FIXTURES / "format.bsl", other)
            before = source.read_bytes()
            result = self.run_tool("format", source, expected=0)
            self.assertIn("змінено: 1/1", result)
            self.assertNotEqual(source.read_bytes(), before)
            self.assertIn('Сообщить("Привет");', source.read_text(encoding="utf-8"))
            self.assertEqual(other.read_bytes(), before)
            formatted = source.read_bytes()
            self.assertIn("змінено: 0/1", self.run_tool("format", source, expected=0))
            self.assertEqual(source.read_bytes(), formatted)

    def test_format_rejects_non_bsl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "leave.txt"
            source.write_text("unchanged", encoding="utf-8")
            self.run_tool("format", source, expected=2)
            self.assertEqual(source.read_text(encoding="utf-8"), "unchanged")


if __name__ == "__main__":
    unittest.main()
