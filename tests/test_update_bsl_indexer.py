"""Перевірки updater без доступу до робочих індексів."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_bsl_indexer.py"
spec = importlib.util.spec_from_file_location("update_bsl_indexer", SCRIPT)
assert spec is not None and spec.loader is not None
updater = importlib.util.module_from_spec(spec)
# Pydantic використовує модуль для побудови типів.
import sys

sys.modules[spec.name] = updater
spec.loader.exec_module(updater)


def create_db(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("create table if not exists sample (value text)")
        db.execute("delete from sample")
        db.execute("insert into sample values (?)", (text,))
        db.commit()


def read_db(path: Path) -> str:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("select value from sample").fetchone()[0]


class TestUpdater(unittest.TestCase):
    def test_daemon_ready_requires_exact_version_and_paths(self):
        roots = [("a", Path("C:/GIT/a")), ("b", Path("C:/GIT/b"))]
        state = {
            "status": "running",
            "version": "1.25.0",
            "paths": [
                {"path": str(roots[0][1]), "status": "ready"},
                {"path": str(roots[1][1]), "status": "ready"},
            ],
        }
        self.assertTrue(updater.daemon_ready(state, "1.25.0", roots))
        self.assertFalse(updater.daemon_ready(state, "1.24.1", roots))
        state["paths"][1]["path"] = "C:/GIT/unrelated"
        self.assertFalse(updater.daemon_ready(state, "1.25.0", roots))
        state["paths"][1] = {"path": str(roots[1][1]), "status": "indexing"}
        self.assertFalse(updater.daemon_ready(state, "1.25.0", roots))

    def test_slow_daemon_does_not_rollback_after_two_minutes(self):
        root = [("a", Path("C:/GIT/a"))]
        waiting = {
            "status": "running",
            "version": "1.25.0",
            "paths": [{"path": str(root[0][1]), "status": "indexing"}],
        }
        ready = {
            "status": "running",
            "version": "1.25.0",
            "paths": [{"path": str(root[0][1]), "status": "ready"}],
        }
        with (
            patch.object(updater, "read_version", return_value="1.25.0"),
            patch.object(
                updater, "daemon_status", side_effect=[waiting] * 30 + [ready]
            ),
            patch.object(updater.time, "monotonic", side_effect=range(0, 2000, 5)),
            patch.object(updater.time, "sleep"),
            patch.object(updater.subprocess, "Popen") as spawn,
        ):
            updater.start_daemon(
                Path("indexer.exe"), {}, Path("unused.log"), root, 1800
            )
            spawn.assert_not_called()

    def test_daemon_timeout_preserves_last_status(self):
        root = [("a", Path("C:/GIT/a"))]
        waiting = {
            "status": "running",
            "version": "1.25.0",
            "paths": [{"path": str(root[0][1]), "status": "indexing"}],
        }
        with (
            patch.object(updater, "read_version", return_value="1.25.0"),
            patch.object(updater, "daemon_status", return_value=waiting),
            patch.object(updater.time, "monotonic", side_effect=[0, 1801]),
            patch.object(updater.time, "sleep"),
            self.assertRaisesRegex(RuntimeError, "indexing"),
        ):
            updater.start_daemon(
                Path("indexer.exe"), {}, Path("unused.log"), root, 1800
            )

    @unittest.skipUnless(os.name == "nt", "Запуск демона підтримує Windows")
    def test_daemon_early_exit_reports_failure(self):
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as temp:
            mock_process = Mock()
            mock_process.poll.return_value = 7
            mock_process.returncode = 7
            with (
                patch.object(updater, "read_version", return_value="1.25.0"),
                patch.object(
                    updater,
                    "daemon_status",
                    side_effect=RuntimeError("not running"),
                ),
                patch.object(updater.subprocess, "Popen", return_value=mock_process),
                self.assertRaisesRegex(RuntimeError, "7"),
            ):
                updater.start_daemon(
                    Path("indexer.exe"), {}, Path(temp) / "daemon.log", [], 1800
                )

    def test_numeric_version(self):
        self.assertGreater(
            updater.version_tuple("v1.22.0"), updater.version_tuple("1.9.9")
        )
        with self.assertRaises(ValueError):
            updater.version_tuple("v1.22.0-rc.1")

    def test_backup_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            db, backup = path / "index.db", path / "backup.db"
            create_db(db, "old")
            updater.backup_db(db, backup)
            create_db(db, "new")
            updater.restore_db(backup, db)
            self.assertEqual(read_db(db), "old")

    def test_paths_reject_missing_index(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            config = path / "daemon.toml"
            config.write_text(
                "[[paths]]\npath = " + json.dumps(str(path)), encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                updater.paths(config)

    @unittest.skipUnless(os.name == "nt", "Оновлення підтримує Windows")
    def test_unchanged_no_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            exe = path / "bsl-indexer.exe"
            exe.write_text("1.22.0", encoding="utf-8")
            args = argparse.Namespace(
                exe=exe, home=path, check_only=False, timeout=60, daemon_timeout=1800
            )
            with (
                patch.object(updater, "read_version", return_value="1.22.0"),
                patch.object(
                    updater, "release", return_value=("1.22.0", "url", "hash")
                ),
                patch.object(updater, "stop_local") as stop,
            ):
                self.assertEqual(updater.update(args).status, "unchanged")
                stop.assert_not_called()
            self.assertFalse((path / "updater.lock").exists())

    @unittest.skipUnless(os.name == "nt", "Оновлення підтримує Windows")
    def test_update_and_rollback(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as temp:
                home = Path(temp)
                exe = home / "bsl-indexer.exe"
                exe.write_text("1.21.2", encoding="utf-8")
                roots = [home / "first", home / "second"]
                for root in roots:
                    create_db(updater.db_path(root), "old")
                (home / "daemon.toml").write_text(
                    "\n".join(
                        f"[[paths]]\npath = {json.dumps(str(root))}" for root in roots
                    ),
                    encoding="utf-8",
                )
                args = argparse.Namespace(
                    exe=exe,
                    home=home,
                    check_only=False,
                    timeout=60,
                    daemon_timeout=1800,
                )

                def download(_url, _digest, work):
                    target = work / "bsl-indexer.exe"
                    target.write_text("1.22.0", encoding="utf-8")
                    return target

                def rebuild(_exe, path, *_args, fail=fail, second=roots[1]):
                    create_db(updater.db_path(path), "new")
                    if fail and path.resolve() == second.resolve():
                        raise RuntimeError("fixture failure")

                with (
                    patch.object(
                        updater,
                        "read_version",
                        side_effect=lambda path, _: path.read_text(encoding="utf-8"),
                    ),
                    patch.object(
                        updater, "release", return_value=("1.22.0", "url", "hash")
                    ),
                    patch.object(updater, "download", side_effect=download),
                    patch.object(updater, "stop_local") as stop,
                    patch.object(updater, "start_daemon") as start,
                    patch.object(updater, "rebuild", side_effect=rebuild),
                ):
                    if fail:
                        with self.assertRaises(RuntimeError):
                            updater.update(args)
                    else:
                        result = updater.update(args)
                        self.assertEqual(
                            (result.status, result.indexed), ("updated", 2)
                        )
                    stop.assert_called()
                    start.assert_called()
                self.assertEqual(
                    exe.read_text(encoding="utf-8"), "1.21.2" if fail else "1.22.0"
                )
                self.assertEqual(
                    [read_db(updater.db_path(x)) for x in roots],
                    ["old" if fail else "new"] * 2,
                )
                self.assertFalse((home / "toolbox-updates" / "pending.json").exists())

    @unittest.skipUnless(os.name == "nt", "Оновлення підтримує Windows")
    def test_interrupted_upgrade_is_not_unchanged(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            exe = home / "bsl-indexer.exe"
            exe.touch()
            marker = home / "toolbox-updates" / "pending.json"
            marker.parent.mkdir()
            marker.write_text("{}", encoding="utf-8")
            args = argparse.Namespace(
                exe=exe, home=home, check_only=False, timeout=60, daemon_timeout=1800
            )
            with self.assertRaises(RuntimeError):
                updater.update(args)


if __name__ == "__main__":
    unittest.main()
