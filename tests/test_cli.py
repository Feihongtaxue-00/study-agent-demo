"""CLI 数据库选择的集成测试，所有数据库均位于临时目录。"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mistake_bank import cli, store


class TestCliDatabaseSelection(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="mistake-bank-cli-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.default_db = self.root / "default" / "mistakes.db"
        self.env_db = self.root / "environment" / "mistakes.db"
        self.explicit_db = self.root / "selected database" / "mistakes.db"

        default_patch = patch.object(store, "DEFAULT_DB_PATH", self.default_db)
        default_patch.start()
        self.addCleanup(default_patch.stop)
        env_patch = patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("MISTAKE_DB", None)

        for db, questions in (
            (self.default_db, ["default marker"]),
            (self.env_db, ["environment marker 1", "environment marker 2"]),
            (self.explicit_db, ["selected marker 1", "selected marker 2", "selected marker 3"]),
        ):
            for question in questions:
                store.add_mistake(question, db=db)
        store.start_unit("environment", "environment target", db=self.env_db)

    def run_cli(self, *args: object) -> str:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = cli.main([str(arg) for arg in args])
        self.assertEqual(result, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        return stdout.getvalue()

    @staticmethod
    def snapshot(db: Path) -> dict[str, list[tuple]]:
        tables = ("meta", "mistake", "mistake_tag", "tag", "review_log", "unit", "attempt")
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return {table: conn.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables}

    @staticmethod
    def questions(db: Path) -> list[str]:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return [row[0] for row in conn.execute("SELECT question FROM mistake ORDER BY id")]

    def test_default_and_environment_precedence(self) -> None:
        env_before = self.snapshot(self.env_db)
        selected_before = self.snapshot(self.explicit_db)

        self.assertIn("现有错题 1 道", self.run_cli("init"))
        self.run_cli("add", "added to default")
        self.assertIn("总题数 2", self.run_cli("stats"))

        # An empty environment variable has the same fallback as an unset one.
        os.environ["MISTAKE_DB"] = ""
        self.run_cli("add", "empty environment uses default")
        self.assertEqual(self.questions(self.default_db), [
            "default marker", "added to default", "empty environment uses default"
        ])
        self.assertEqual(self.snapshot(self.env_db), env_before)
        self.assertEqual(self.snapshot(self.explicit_db), selected_before)

        os.environ["MISTAKE_DB"] = str(self.env_db)
        default_before = self.snapshot(self.default_db)
        self.assertIn("现有错题 2 道", self.run_cli("init"))
        self.run_cli("add", "added through environment")
        self.assertIn("总题数 3", self.run_cli("stats"))
        self.assertEqual(self.questions(self.env_db), [
            "environment marker 1", "environment marker 2", "added through environment"
        ])
        self.assertEqual(self.snapshot(self.default_db), default_before)
        self.assertEqual(self.snapshot(self.explicit_db), selected_before)

    def test_explicit_init_takes_precedence_over_environment(self) -> None:
        os.environ["MISTAKE_DB"] = str(self.env_db)
        default_before = self.snapshot(self.default_db)
        env_before = self.snapshot(self.env_db)
        fresh_db = self.root / "fresh" / "new.db"

        self.assertIn("现有错题 0 道", self.run_cli("--db", fresh_db, "init"))
        self.assertTrue(fresh_db.is_file())
        self.assertEqual(self.questions(fresh_db), [])
        self.assertIn("现有错题 3 道", self.run_cli("--db", self.explicit_db, "init"))
        self.assertEqual(os.environ["MISTAKE_DB"], str(self.env_db))
        self.assertEqual(self.snapshot(self.default_db), default_before)
        self.assertEqual(self.snapshot(self.env_db), env_before)

    def test_explicit_database_read_commands(self) -> None:
        os.environ["MISTAKE_DB"] = str(self.env_db)
        default_before = self.snapshot(self.default_db)
        env_before = self.snapshot(self.env_db)

        due = self.run_cli("--db", self.explicit_db, "due")
        self.assertIn("到期 3 道", due)
        self.assertIn("selected marker 1", due)
        self.assertNotIn("environment marker", due)
        search = self.run_cli("--db", self.explicit_db, "search", "marker")
        self.assertIn("命中 3 道", search)
        self.assertIn("selected marker 1", search)
        self.assertNotIn("environment marker", search)
        self.assertIn("总题数 3", self.run_cli("--db", self.explicit_db, "stats"))
        shown = json.loads(self.run_cli("--db", self.explicit_db, "show", 1))
        self.assertEqual(shown["question"], "selected marker 1")

        export = self.root / "selected.json"
        self.run_cli("--db", self.explicit_db, "export", export)
        payload = json.loads(export.read_text(encoding="utf-8"))
        self.assertEqual(payload["count"], 3)
        self.assertEqual([item["question"] for item in payload["mistakes"]], [
            "selected marker 1", "selected marker 2", "selected marker 3"
        ])
        self.assertEqual(self.snapshot(self.default_db), default_before)
        self.assertEqual(self.snapshot(self.env_db), env_before)

    def test_explicit_database_write_commands_and_week(self) -> None:
        os.environ["MISTAKE_DB"] = str(self.env_db)
        default_before = self.snapshot(self.default_db)
        env_before = self.snapshot(self.env_db)

        self.run_cli("--db", self.explicit_db, "add", "selected addition")
        self.run_cli("--db", self.explicit_db, "review", 1, 2, "--note", "selected review")
        started = self.run_cli("--db", self.explicit_db, "start", "maths", "selected target")
        self.assertIn("单元 #1 开始", started)
        self.run_cli("--db", self.explicit_db, "attempt", "selected attempt", "-u", 1, "--wrong")
        self.run_cli("--db", self.explicit_db, "end", 1, "-m", 17, "-i", 2, "-r", 3)

        week = self.run_cli("--db", self.explicit_db, "week")
        self.assertIn("1 个单元 / 17.0 分钟", week)
        self.assertIn("独立完成率 0%", week)
        self.assertIn("selected target", week)
        self.assertNotIn("environment target", week)
        self.assertEqual(self.questions(self.explicit_db)[-1], "selected addition")
        selected = self.snapshot(self.explicit_db)
        self.assertEqual(len(selected["review_log"]), 1)
        self.assertEqual(len(selected["unit"]), 1)
        self.assertEqual(len(selected["attempt"]), 1)
        shown = json.loads(self.run_cli("--db", self.explicit_db, "show", 1))
        self.assertEqual(shown["review_count"], 1)
        self.assertEqual(os.environ["MISTAKE_DB"], str(self.env_db))
        self.assertEqual(self.snapshot(self.default_db), default_before)
        self.assertEqual(self.snapshot(self.env_db), env_before)

    def test_backup_and_json_use_explicit_database(self) -> None:
        os.environ["MISTAKE_DB"] = str(self.env_db)
        default_before = self.snapshot(self.default_db)
        env_before = self.snapshot(self.env_db)
        expected = self.questions(self.explicit_db)

        output = self.run_cli("--db", self.explicit_db, "backup", "--json")
        self.assertIn("3 道错题", output)
        archive = self.explicit_db.parent / "archive"
        backups = list(archive.glob("mistakes-*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.questions(backups[0]), expected)
        payload = json.loads(backups[0].with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual([item["question"] for item in payload["mistakes"]], expected)
        self.assertEqual(payload["count"], 3)
        self.assertFalse((self.env_db.parent / "archive").exists())
        self.assertFalse((self.default_db.parent / "archive").exists())

        destination = self.root / "custom backup" / "snapshot.db"
        self.run_cli("--db", self.explicit_db, "backup", "--out", destination)
        self.assertEqual(self.questions(destination), expected)
        self.assertEqual(self.snapshot(self.default_db), default_before)
        self.assertEqual(self.snapshot(self.env_db), env_before)

    def test_empty_explicit_database_is_rejected_before_any_operation(self) -> None:
        before = {db: self.snapshot(db) for db in (self.default_db, self.env_db, self.explicit_db)}
        for env_value in (None, str(self.env_db)):
            if env_value is None:
                os.environ.pop("MISTAKE_DB", None)
            else:
                os.environ["MISTAKE_DB"] = env_value
            for db_arg in (("--db", ""), ("--db", "   "), ("--db", "\t"), ("--db=",)):
                for command in (("init",), ("add", "must not be added"), ("backup", "--json")):
                    with self.subTest(env=env_value, db_arg=db_arg, command=command):
                        stdout, stderr = io.StringIO(), io.StringIO()
                        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                            cli.main([*db_arg, *command])
                        self.assertEqual(error.exception.code, 2)
                        self.assertEqual(stdout.getvalue(), "")
                        self.assertIn("数据库路径不能为空", stderr.getvalue())
        for db, expected in before.items():
            self.assertEqual(self.snapshot(db), expected)
            self.assertFalse((db.parent / "archive").exists())

    def test_module_entry_point_uses_explicit_database(self) -> None:
        default_before = self.snapshot(self.default_db)
        env_before = self.snapshot(self.env_db)
        env = os.environ.copy()
        env["MISTAKE_DB"] = str(self.env_db)
        env["PYTHONUTF8"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        project_root = str(Path(__file__).resolve().parents[1])
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (project_root, env.get("PYTHONPATH"))))
        # Patch the fallback in the child too, so even a regression can only touch a temporary DB.
        script = (
            "import runpy, sys; from pathlib import Path; from mistake_bank import store; "
            "store.DEFAULT_DB_PATH = Path(sys.argv.pop(1)); "
            "runpy.run_module('mistake_bank.cli', run_name='__main__', alter_sys=True)"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.default_db), "--db", str(self.explicit_db),
             "add", "added from module entry point"],
            cwd=self.root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.questions(self.explicit_db)[-1], "added from module entry point")
        self.assertEqual(self.snapshot(self.default_db), default_before)
        self.assertEqual(self.snapshot(self.env_db), env_before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
