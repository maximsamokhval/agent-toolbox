"""CLI-тести; реальні контейнери беруться з окремого публічного checkout v8unpack."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "v8_archive.py"
UPSTREAM = os.environ.get("V8_TEST_FIXTURES")


class TestV8Archive(unittest.TestCase):
    def invoke(self, *args: str | Path, expected: int) -> dict:
        result = subprocess.run(
            ["uv", "run", "--quiet", str(SCRIPT), *map(str, args), "--json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=660,
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertFalse(result.stderr if expected == 0 else result.stdout)
        content = result.stdout if expected == 0 else result.stderr
        self.assertEqual(len(content.splitlines()), 1)
        return json.loads(content)

    def test_help(self):
        result = subprocess.run(
            ["uv", "run", "--quiet", str(SCRIPT), "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("Приклади використання для AI-агентів", result.stdout)
        self.assertIn("extract report.epf src", result.stdout)

    def test_malformed_input_and_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Некоректний.epf"
            source.write_bytes(b"not a 1C container")
            target = root / "existing"
            target.mkdir()
            sentinel = target / "keep.txt"
            sentinel.write_text("keep", encoding="utf-8")
            self.assertEqual(
                self.invoke("extract", source, target, expected=2)["code"], "EXISTS"
            )
            self.assertEqual(sentinel.read_text(), "keep")
            result = self.invoke("extract", source, root / "new", expected=2)
            self.assertEqual(result["code"], "ENGINE_FAILED")
            self.assertFalse((root / "new").exists())
            self.assertEqual(source.read_bytes(), b"not a 1C container")

    def test_build_refuses_version_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "package"
            source.mkdir()
            (source / "src").mkdir()
            (source / "src" / "Module.bsl").write_text("// test", encoding="utf-8")
            (source / ".v8-archive.json").write_text(
                '{"engine_version":"0.0.1","suffix":".epf"}', encoding="utf-8"
            )
            self.assertEqual(
                self.invoke("build", source, root / "new.epf", expected=2)["code"],
                "VERSION_MISMATCH",
            )
            self.assertFalse((root / "new.epf").exists())

    @unittest.skipUnless(
        UPSTREAM, "V8_TEST_FIXTURES: шлях до публічного upstream checkout"
    )
    def test_roundtrip_real_formats(self):
        fixtures = [
            "ExternalDataProcessor803/ВнешняяОбработка803.epf",
            "ConfigurationExtension803/Расширение1.cfe",
            "Configuration803/1Cv8.cf",
            "ExternalReport803/ВнешнийОтчёт803.erf",
        ]
        for fixture in fixtures:
            with (
                self.subTest(fixture=fixture),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                source = Path(UPSTREAM) / fixture
                original = source.read_bytes()
                package = root / "Пакет з пробілами"
                first = self.invoke("extract", source, package, expected=0)
                self.assertGreater(first["json_files"], 0)
                target = root / ("new" + source.suffix)
                if source.suffix == ".epf":
                    rejected = self.invoke("build", package, target, expected=2)
                    self.assertEqual(rejected["code"], "VERIFY_FAILED")
                    self.assertFalse(target.exists())
                    built = self.invoke(
                        "build", package, target, "--allow-metadata-drift", expected=0
                    )
                    self.assertGreater(built["metadata_differences"], 0)
                else:
                    built = self.invoke("build", package, target, expected=0)
                self.assertEqual(built["bsl"], first["bsl"])
                final = self.invoke("extract", target, root / "recheck", expected=0)
                self.assertEqual(final["bsl"], first["bsl"])
                self.assertEqual(final["json_files"], first["json_files"])
                self.assertEqual(source.read_bytes(), original)
                old = target.read_bytes()
                self.assertEqual(
                    self.invoke("build", package, target, expected=2)["code"], "EXISTS"
                )
                self.assertEqual(target.read_bytes(), old)


if __name__ == "__main__":
    unittest.main()
