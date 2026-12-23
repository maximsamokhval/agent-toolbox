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
            args = argparse.Namespace(exe=exe, home=path, check_only=False, timeout=60)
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
                    exe=exe, home=home, check_only=False, timeout=60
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
            args = argparse.Namespace(exe=exe, home=home, check_only=False, timeout=60)
            with self.assertRaises(RuntimeError):
                updater.update(args)


if __name__ == "__main__":
    unittest.main()
