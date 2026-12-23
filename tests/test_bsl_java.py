"""Перевірка вибору Java за байткодом, незалежно від версії релізу."""

import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import check_bsl


def class_header(major: int) -> bytes:
    return b"\xca\xfe\xba\xbe\x00\x00" + (major + 44).to_bytes(2, "big")


class TestJavaCompatibility(unittest.TestCase):
    def test_boot_jar_uses_application_target_not_launcher_or_build_jdk(self):
        with tempfile.TemporaryDirectory() as directory:
            jar = Path(directory) / "arbitrary.jar"
            for major in (21, 25):
                with zipfile.ZipFile(jar, "w") as archive:
                    archive.writestr(
                        "META-INF/MANIFEST.MF",
                        "Manifest-Version: 1.0\r\n"
                        "Build-Jdk-Spec: 99\r\n"
                        "Main-Class: launcher.Main\r\n"
                        "Start-Class: example.\r\n Application\r\n\r\n",
                    )
                    archive.writestr("launcher/Main.class", class_header(17))
                    archive.writestr(
                        "BOOT-INF/classes/example/Application.class",
                        class_header(major),
                    )
                    archive.writestr(
                        "BOOT-INF/classes/META-INF/versions/99/example/Application.class",
                        class_header(99),
                    )
                self.assertEqual(check_bsl.required_java(jar), major)

    def test_rejects_non_executable_jar(self):
        with tempfile.TemporaryDirectory() as directory:
            jar = Path(directory) / "broken.jar"
            jar.write_bytes(b"not a jar")
            with self.assertRaisesRegex(ValueError, "вимоги Java"):
                check_bsl.required_java(jar)

    def test_version_parser(self):
        for line, expected in [
            ('openjdk version "21.0.4" 2024-07-16', 21),
            ('java version "25.0.1" 2025-10-21 LTS', 25),
            ('openjdk version "25-ea"', 25),
            ('java version "1.8.0_442"', 8),
        ]:
            with self.subTest(line=line):
                self.assertEqual(check_bsl.java_major(line), expected)
        with self.assertRaises(ValueError):
            check_bsl.java_major("java not found")

    @patch("scripts.check_bsl.Path.is_file", return_value=True)
    @patch("scripts.check_bsl.java_candidates", return_value=["java21", "java25"])
    @patch("scripts.check_bsl.subprocess.run")
    def test_automatically_selects_compatible_java(self, run, candidates, is_file):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, b"", b'openjdk version "21.0.4"'),
            subprocess.CompletedProcess([], 0, b"", b'openjdk version "25.0.1"'),
        ]
        self.assertEqual(check_bsl.resolve_java(None, 25), "java25")
        self.assertEqual(run.call_count, 2)

    @patch("scripts.check_bsl.Path.is_file", return_value=True)
    @patch("scripts.check_bsl.java_candidates", return_value=["java21", "java25"])
    @patch("scripts.check_bsl.subprocess.run")
    def test_keeps_compatible_java21_for_old_jar(self, run, candidates, is_file):
        run.return_value = subprocess.CompletedProcess(
            [], 0, b"", b'openjdk version "21.0.4"'
        )
        self.assertEqual(check_bsl.resolve_java(None, 21), "java21")
        self.assertEqual(run.call_count, 1)

    @patch("scripts.check_bsl.Path.is_file", return_value=True)
    @patch("scripts.check_bsl.subprocess.run")
    def test_explicit_incompatible_java_is_never_replaced(self, run, is_file):
        run.return_value = subprocess.CompletedProcess(
            [], 0, b"", b'openjdk version "21.0.4"'
        )
        with self.assertRaisesRegex(RuntimeError, "Java 25.*Java 21"):
            check_bsl.resolve_java(Path("java21"), 25)
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
