"""上课、续课和存档链路的测试，全部使用临时数据库和周计划。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mistake_bank import lesson, store


class LessonCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="study-lesson-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "data" / "study.db"
        store.init_db(self.db)
        (self.root / "week.md").write_text(
            "# 本周\n- [ ] H1 · 数学\n- [ ] C1 · C\n", encoding="utf-8"
        )

    def test_full_lesson_recovery_and_archive(self):
        # 未完成的单元可以在新调用中恢复，不会自动创建第二个。
        unit = lesson.start("maths", "罗尔定理", db=self.db)
        uid = unit["id"]
        with self.assertRaisesRegex(ValueError, "已有未结束单元"):
            lesson.start("c", "函数", db=self.db)
        lesson.attempt(uid, "为什么存在水平切线？", correct=False,
                       first_try=False, can_explain=False, error_reason="concept", db=self.db)
        lesson.checkpoint(uid, progress="先看最值", blocker="条件仍不清楚",
                          next_step="为什么最值可能在内部？", last_answer="因为两端相等",
                          last_feedback="还需区分常函数", db=self.db)
        state = lesson.status(db=self.db, root=self.root)
        self.assertEqual(state["database"], str(self.db.resolve()))
        self.assertEqual(state["open_units"][0]["id"], uid)
        self.assertEqual(state["open_units"][0]["attempts"][0]["correct"], 0)
        self.assertEqual(state["open_units"][0]["checkpoint"]["last_answer"], "因为两端相等")
        self.assertEqual(state["open_units"][0]["checkpoint"]["next_step"], "为什么最值可能在内部？")

        done = lesson.finish(uid, progress="分析了一个反例", blocker="仍需证明内部极值",
                             next_step="先讨论常函数", plan_item="H1", completed=False,
                             db=self.db, root=self.root)
        self.assertFalse(done["sync"]["errors"])
        self.assertEqual(done["sync"]["backup"]["integrity"], "ok")
        self.assertIn("- [ ] H1", (self.root / "week.md").read_text(encoding="utf-8"))
        closed = store.get_unit(uid, db=self.db)
        self.assertIsNone(closed["actual_min"])
        self.assertIsNone(closed["recall"])
        self.assertIn("[interrupts_unknown]", closed["notes"])
        log = Path(done["sync"]["log"])
        self.assertTrue(log.read_text(encoding="utf-8").startswith("# 高数 · 单元日志"))
        self.assertIn("未完成", log.read_text(encoding="utf-8"))
        self.assertIn("先讨论常函数", log.read_text(encoding="utf-8"))
        self.assertEqual(lesson.status(db=self.db, root=self.root)["pending_sync"], [])
        snapshot = Path(done["sync"]["backup"]["path"])
        with store.session(snapshot) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attempt").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT next_step FROM lesson_checkpoint").fetchone()[0], "先讨论常函数")
        # 重试不会重复写入日志，也不会覆盖先前的课堂总结。
        retry = lesson.finish(uid, progress="不会被覆盖", next_step="不会被覆盖",
                              completed=True, db=self.db, root=self.root)
        self.assertTrue(retry["already_closed"])
        self.assertEqual(log.read_text(encoding="utf-8").count(f"<!-- lesson-unit:{uid} -->"), 1)
        self.assertIn("- [ ] H1", (self.root / "week.md").read_text(encoding="utf-8"))

    def test_completed_lesson_marks_only_selected_plan(self):
        uid = lesson.start("c", "函数", db=self.db)["id"]
        result = lesson.finish(uid, progress="能独立写原型", next_step="解释值传递",
                               plan_item="C1", completed=True, actual_min=20,
                               interrupts=0, recall=2, db=self.db, root=self.root)
        self.assertFalse(result["sync"]["errors"])
        self.assertTrue(result["sync"]["plan_marked"])
        self.assertEqual((self.root / "week.md").read_text(encoding="utf-8"),
                         "# 本周\n- [ ] H1 · 数学\n- [x] C1 · C\n")
        unit = store.get_unit(uid, db=self.db)
        self.assertEqual(unit["actual_min"], 20)
        self.assertEqual(unit["recall"], 2)

    def test_review_records_practice_and_schedule_once(self):
        wrong = store.add_mistake("复习题", answer="答案", subject="maths", db=self.db)
        uid = lesson.start("maths", "复习", db=self.db)["id"]
        result = lesson.review(uid, wrong["id"], 1, correct=True, hint_level=1,
                               first_try=False, can_explain=True, db=self.db)
        self.assertEqual(result["attempt"]["mistake_id"], wrong["id"])
        self.assertEqual(result["review"]["review_count"], 1)
        self.assertEqual(len(store.get_unit(uid, db=self.db)["attempts"]), 1)
        self.assertEqual(len(store.review_history(wrong["id"], db=self.db)), 1)
        before = store.get_mistake(wrong["id"], db=self.db)["review_count"]
        lesson.finish(uid, progress="复习一次", next_step="解释答案", db=self.db, root=self.root)
        with self.assertRaises(ValueError):
            lesson.review(uid, wrong["id"], 2, correct=True, db=self.db)
        self.assertEqual(store.get_mistake(wrong["id"], db=self.db)["review_count"], before)

    def test_finish_recovers_unit_ended_by_store(self):
        uid = store.start_unit("maths", "旧单元", db=self.db)["id"]
        store.end_unit(uid, actual_min=20, interrupts=0, recall=2, db=self.db)
        result = lesson.finish(uid, progress="补写收尾", next_step="下次继续",
                               db=self.db, root=self.root)
        self.assertTrue(result["already_closed"])
        self.assertFalse(result["sync"]["errors"])
        log = Path(result["sync"]["log"])
        self.assertIn(f"<!-- lesson-unit:{uid} -->", log.read_text(encoding="utf-8"))
        self.assertEqual(lesson.status(db=self.db, root=self.root)["pending_sync"], [])

    def test_story_and_newest_log_first(self):
        first = lesson.start("maths", "first target", db=self.db)["id"]
        lesson.finish(first, progress="first progress", next_step="first next",
                      story="3", db=self.db, root=self.root)
        second = lesson.start("maths", "second target", db=self.db)["id"]
        lesson.finish(second, progress="second progress", next_step="second next",
                      story="4", db=self.db, root=self.root)
        log = next((self.root / "maths" / "log").glob("*.md"))
        text = log.read_text(encoding="utf-8")
        self.assertLess(text.index("second target"), text.index("first target"))
        self.assertIn("故事#4", text)
        self.assertIn("故事#3", text)
        recent = lesson.status(db=self.db, root=self.root)["recent_stories"]
        self.assertEqual(recent[0]["story"], "4")

    def test_unknown_subject_syncs_to_generic_log(self):
        uid = lesson.start("english", "grammar", db=self.db)["id"]
        result = lesson.finish(uid, progress="学了一个点", next_step="继续",
                               db=self.db, root=self.root)
        self.assertFalse(result["sync"]["errors"])
        log = Path(result["sync"]["log"])
        self.assertTrue(log.is_file())
        self.assertIn("subjects", str(log))
        self.assertEqual(lesson.status(db=self.db, root=self.root)["pending_sync"], [])

    def test_sync_failure_is_visible_and_retryable(self):
        uid = lesson.start("maths", "积分", db=self.db)["id"]
        with patch.object(lesson.store, "backup_db", side_effect=OSError("磁盘不可写")):
            result = lesson.finish(uid, progress="学到一半", next_step="继续例题",
                                   db=self.db, root=self.root)
        self.assertIn("磁盘不可写", result["sync"]["errors"][0])
        self.assertEqual(lesson.status(db=self.db, root=self.root)["pending_sync"][0]["unit_id"], uid)
        result = lesson.sync(uid, db=self.db, root=self.root)
        self.assertEqual(result["errors"], [])
        self.assertEqual(lesson.status(db=self.db, root=self.root)["pending_sync"], [])
        self.assertEqual(Path(result["log"]).read_text(encoding="utf-8").count(f"<!-- lesson-unit:{uid} -->"), 1)

    def test_no_accidental_empty_database(self):
        missing = self.root / "missing.db"
        with self.assertRaises(FileNotFoundError):
            lesson.status(db=missing, root=self.root)
        self.assertFalse(missing.exists())
        invalid = self.root / "empty.db"
        invalid.touch()
        with self.assertRaises(ValueError):
            lesson.start("maths", "定理", db=invalid)

    def test_existing_uncheckpointed_unit_remains_recoverable(self):
        original = store.start_unit("maths", "已有单元", db=self.db)
        store.log_attempt("已有问题", unit_id=original["id"], correct=False, db=self.db)
        state = lesson.status(db=self.db, root=self.root)
        self.assertIsNone(state["open_units"][0]["checkpoint"])
        lesson.checkpoint(original["id"], progress="只确认已有记录",
                          next_step="重新问已有问题", db=self.db)
        state = lesson.status(db=self.db, root=self.root)
        self.assertEqual(state["open_units"][0]["checkpoint"]["next_step"], "重新问已有问题")
        self.assertEqual(len(state["open_units"][0]["attempts"]), 1)

    def test_registered_database_detects_accidental_empty_replacement(self):
        marker_dir = self.root / "data"
        with store.session(self.db) as conn:
            identity = conn.execute("SELECT value FROM meta WHERE key='created_at'").fetchone()[0]
        (marker_dir / "lesson-bank.json").write_text(json.dumps({"created_at": identity}), encoding="utf-8")
        with patch.object(lesson.store, "PROJECT_DIR", self.root):
            with patch.object(lesson.store, "db_path", return_value=self.db):
                self.assertEqual(lesson.status(root=self.root)["database"], str(self.db.resolve()))
            other = self.root / "other.db"
            store.init_db(other)
            with store.session(other) as conn:
                conn.execute("UPDATE meta SET value='another-bank' WHERE key='created_at'")
            with patch.object(lesson.store, "db_path", return_value=other):
                with self.assertRaisesRegex(ValueError, "身份与已登记学习库不符"):
                    lesson.status(root=self.root)
                # A deliberately selected alternate bank is still accessible.
                self.assertEqual(lesson.status(db=other, root=self.root)["open_units"], [])

    def test_cli_status_and_failed_sync_exit(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = lesson.main(["--db", str(self.db), "status"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output.getvalue())["open_units"], [])
        uid = lesson.start("maths", "积分", db=self.db)["id"]
        with patch.object(lesson.store, "backup_db", side_effect=OSError("磁盘不可写")):
            with patch.object(lesson.store, "PROJECT_DIR", self.root):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = lesson.main(["--db", str(self.db), "finish", str(uid),
                                      "--progress", "学过一步", "--next-step", "继续例题"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
