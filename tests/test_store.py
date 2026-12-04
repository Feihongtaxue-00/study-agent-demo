"""store 层测试：python -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

_tmpdir = tempfile.mkdtemp(prefix="mistake-bank-test-")
os.environ["MISTAKE_DB"] = str(Path(_tmpdir) / "test.db")

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mistake_bank import analysis  # noqa: E402
from mistake_bank import store  # noqa: E402


class BaseCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        store.init_db()

    def setUp(self) -> None:
        store.reset()
        shutil.rmtree(Path(_tmpdir) / "archive", ignore_errors=True)


class TestCrud(BaseCase):
    def test_add_and_get(self):
        rec = store.add_mistake(
            "求 y = sin(2x) 的导数",
            answer="2cos(2x)",
            subject="maths",
            topic="导数",
            error_reason="粗心",
            tags=["求导", "复合函数"],
            difficulty=4,
        )
        self.assertGreater(rec["id"], 0)
        self.assertEqual(rec["error_reason"], "careless")
        self.assertEqual(rec["error_reason_label"], "粗心")
        self.assertEqual(sorted(rec["tags"]), sorted(["求导", "复合函数"]))
        self.assertEqual(rec["state"], "new")
        self.assertTrue(rec["is_due"])  # 新题立即到期

        again = store.get_mistake(rec["id"])
        assert again is not None
        self.assertEqual(again["question"], rec["question"])

    def test_add_requires_question(self):
        with self.assertRaises(ValueError):
            store.add_mistake("   ")

    def test_difficulty_range(self):
        with self.assertRaises(ValueError):
            store.add_mistake("x", difficulty=9)

    def test_update_partial(self):
        rec = store.add_mistake("q", subject="maths", tags=["a"])
        updated = store.update_mistake(rec["id"], notes="补一句", tags=["a", "b"])
        self.assertEqual(updated["notes"], "补一句")
        self.assertEqual(sorted(updated["tags"]), ["a", "b"])
        self.assertEqual(updated["question"], "q")  # 未传的字段不变

    def test_update_rejects_unknown_field(self):
        rec = store.add_mistake("q")
        with self.assertRaises(ValueError):
            store.update_mistake(rec["id"], id=999)

    def test_update_missing_raises(self):
        with self.assertRaises(LookupError):
            store.update_mistake(424242, notes="x")

    def test_archive_and_delete(self):
        rec = store.add_mistake("q")
        self.assertTrue(store.archive_mistake(rec["id"]))
        self.assertEqual(store.get_stats()["total"], 0)  # 归档不计入
        self.assertEqual(store.search_mistakes()["total"], 0)
        self.assertEqual(store.search_mistakes(include_archived=True)["total"], 1)
        self.assertTrue(store.delete_mistake(rec["id"]))
        self.assertIsNone(store.get_mistake(rec["id"]))

    def test_bulk_atomic(self):
        rows = [{"question": "q1"}, {"question": "q2"}]
        out = store.add_mistakes_bulk(rows)
        self.assertEqual(len(out), 2)
        with self.assertRaises(ValueError):
            store.add_mistakes_bulk([{"question": "ok"}, {"question": ""}])
        self.assertEqual(store.search_mistakes()["total"], 2)  # 回滚成功

    def test_tag_reuse_case_insensitive(self):
        store.add_mistake("q1", tags=["Derivative"])
        store.add_mistake("q2", tags=["derivative"])
        tags = store.list_tags()
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0]["n"], 2)


class TestSearch(BaseCase):
    def setUp(self) -> None:
        super().setUp()
        store.add_mistake("导数的几何意义是什么", answer="切线斜率", subject="maths", topic="导数", tags=["求导"])
        store.add_mistake("指针和数组的关系", answer="数组名退化为指针", subject="c", topic="指针", tags=["内存"])
        store.add_mistake("过去完成时的用法", answer="had done", subject="english", topic="时态")

    def test_query_chinese_substring(self):
        res = store.search_mistakes("导数")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["subject"], "maths")

    def test_query_two_chars(self):
        # 中文 2 字查询，FTS5 分词器会漏，LIKE 不会
        self.assertEqual(store.search_mistakes("切线")["total"], 1)

    def test_query_in_answer(self):
        self.assertEqual(store.search_mistakes("退化")["total"], 1)

    def test_subject_and_tag_filter(self):
        self.assertEqual(store.search_mistakes(subject="c")["total"], 1)
        self.assertEqual(store.search_mistakes(tags=["求导"])["total"], 1)
        self.assertEqual(store.search_mistakes(tags=["求导", "内存"])["total"], 0)

    def test_like_wildcards_are_literal(self):
        store.add_mistake("100% 正确")
        # 用户输入 % 不应变成通配符匹配全部
        self.assertEqual(store.search_mistakes("%")["total"], 1)

    def test_pagination(self):
        res = store.search_mistakes(limit=2, offset=0)
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["total"], 3)
        res2 = store.search_mistakes(limit=2, offset=2)
        self.assertEqual(res2["count"], 1)

    def test_due_only_filter(self):
        rec = store.add_mistake("未来题", subject="maths")
        store.update_mistake(rec["id"], due_at=int(time.time()) + 86400)
        self.assertEqual(store.search_mistakes(due_only=True)["total"], 3)

    def test_query_with_every_order_by(self):
        # 曾经的 bug：query + order_by != auto 时多传 3 个绑定参数
        for order in ("auto", "due", "created", "difficulty", "lapses", "nonsense"):
            res = store.search_mistakes("导数", order_by=order)
            self.assertEqual(res["total"], 1, order)

    def test_query_order_by_created_keeps_filters(self):
        res = store.search_mistakes("的", subject="english", order_by="created")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["subject"], "english")


class TestSchedule(BaseCase):
    def test_good_first_review_one_day(self):
        rec = store.add_mistake("q")
        out = store.record_review(rec["id"], 2)
        self.assertAlmostEqual(out["interval_days"], 1.0, places=3)
        self.assertEqual(out["state"], "review")
        self.assertEqual(out["review_count"], 1)

    def test_good_then_three_then_ease(self):
        rec = store.add_mistake("q")
        store.record_review(rec["id"], 2)
        second = store.record_review(rec["id"], 2)
        self.assertAlmostEqual(second["interval_days"], 3.0, places=3)
        third = store.record_review(rec["id"], 2)
        self.assertAlmostEqual(third["interval_days"], 3.0 * 2.5, places=2)

    def test_again_is_next_day(self):
        # v2：0 分不再排 10 分钟后 —— 单元到点就停，10 分钟后的重问不可能发生
        rec = store.add_mistake("q")
        out = store.record_review(rec["id"], 0)
        self.assertAlmostEqual(out["interval_days"], 1.0, places=3)
        self.assertEqual(out["state"], "learning")

    def test_barely_is_next_day_then_grows(self):
        rec = store.add_mistake("q")
        first = store.record_review(rec["id"], 1)
        self.assertAlmostEqual(first["interval_days"], 1.0, places=3)
        self.assertEqual(first["state"], "review")
        second = store.record_review(rec["id"], 1)
        self.assertAlmostEqual(second["interval_days"], 1.2, places=3)

    def test_again_after_review_counts_lapse(self):
        rec = store.add_mistake("q")
        store.record_review(rec["id"], 2)
        out = store.record_review(rec["id"], 0)
        self.assertEqual(out["state"], "lapsed")
        self.assertEqual(out["mistake"]["lapses"], 1)

    def test_easy_jumps(self):
        rec = store.add_mistake("q")
        out = store.record_review(rec["id"], 3)
        self.assertGreaterEqual(out["interval_days"], 4.0)
        self.assertGreater(out["ease"], 2.5)

    def test_ease_floor(self):
        rec = store.add_mistake("q")
        for _ in range(10):
            store.record_review(rec["id"], 0)
        self.assertGreaterEqual(store.get_mistake(rec["id"])["ease"], 1.3)

    def test_interval_cap(self):
        rec = store.add_mistake("q")
        for _ in range(30):
            store.record_review(rec["id"], 3)
        self.assertLessEqual(store.get_mistake(rec["id"])["interval_days"], 365.0)

    def test_history_logged(self):
        rec = store.add_mistake("q")
        store.record_review(rec["id"], 2, note="n1")
        store.record_review(rec["id"], 1, note="n2")
        hist = store.review_history(rec["id"])
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0]["note"], "n2")  # 倒序
        self.assertEqual(hist[0]["rating_label"], "勉强")

    def test_archived_cannot_review(self):
        rec = store.add_mistake("q")
        store.archive_mistake(rec["id"])
        with self.assertRaises(ValueError):
            store.record_review(rec["id"], 2)

    def test_bad_rating(self):
        rec = store.add_mistake("q")
        with self.assertRaises(ValueError):
            store.record_review(rec["id"], 7)


class TestDueAndStats(BaseCase):
    def test_due_queue_ordering(self):
        a = store.add_mistake("a")
        b = store.add_mistake("b")
        store.update_mistake(a["id"], due_at=int(time.time()) - 100)
        store.update_mistake(b["id"], due_at=int(time.time()) - 10)
        res = store.list_due()
        self.assertEqual([i["id"] for i in res["items"]], [a["id"], b["id"]])

    def test_suspended_excluded_from_due(self):
        rec = store.add_mistake("q")
        store.update_mistake(rec["id"], state="suspended")
        self.assertEqual(store.list_due()["total_due"], 0)

    def test_stats_shape(self):
        store.add_mistake("q1", subject="maths", error_reason="careless", topic="导数", tags=["求导"])
        store.add_mistake("q2", subject="maths", error_reason="concept")
        store.add_mistake("q3", subject="english")
        s = store.get_stats()
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["due_now"], 3)
        self.assertEqual(len(s["by_subject"]), 2)
        reasons = {r["error_reason"]: r["n"] for r in s["by_error_reason"]}
        labels = {r["error_reason"]: r["label"] for r in s["by_error_reason"]}
        self.assertEqual(reasons["careless"], 1)
        self.assertEqual(reasons["unknown"], 1)
        self.assertEqual(labels["careless"], "粗心")
        self.assertEqual(labels["concept"], "概念不清")

    def test_stats_accuracy(self):
        rec = store.add_mistake("q")
        store.record_review(rec["id"], 2)
        store.record_review(rec["id"], 0)
        s = store.get_stats()
        self.assertAlmostEqual(s["accuracy"], 0.5)
        self.assertEqual(s["last_7d"]["reviews"], 2)

    def test_export(self):
        store.add_mistake("q", tags=["x"])
        out = Path(_tmpdir) / "export.json"
        n = store.export_json(out)
        self.assertEqual(n, 1)
        self.assertIn("q", out.read_text(encoding="utf-8"))


class TestUnits(BaseCase):
    """单元 + 作答流水：所有比例的分母。"""

    def test_start_and_end_unit(self):
        u = store.start_unit("maths", "变上限积分求导", planned_min=25)
        self.assertTrue(u["open"])
        self.assertEqual(u["planned_min"], 25)

        store.log_attempt("Φ(x)=∫f 求导", unit_id=u["id"], correct=True,
                          first_try=True, can_explain=True)
        store.log_attempt("上限是 x² 的题", unit_id=u["id"], correct=False,
                          hint_level=1, error_reason="concept")

        done = store.end_unit(u["id"], actual_min=22, interrupts=1, recall=2)
        self.assertFalse(done["open"])
        self.assertEqual(done["actual_min"], 22.0)
        s = done["stats"]
        self.assertEqual(s["attempts"], 2)
        self.assertEqual(s["independent"], 1)
        self.assertAlmostEqual(s["independent_rate"], 0.5)

    def test_start_unit_guard_and_allow_open(self):
        first = store.start_unit("maths", "t1")
        with self.assertRaises(ValueError):
            store.start_unit("c", "t2")
        second = store.start_unit("c", "t2", allow_open=True)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(len(store.list_units(1)), 2)

    def test_end_unit_validates_and_guards(self):
        unit = store.start_unit("maths", "target")
        with self.assertRaises(ValueError):
            store.end_unit(unit["id"], actual_min=-1)
        done = store.end_unit(unit["id"], actual_min=20, interrupts=0, recall=2)
        self.assertEqual(done["actual_min"], 20.0)
        with self.assertRaises(ValueError):
            store.end_unit(unit["id"])
        with self.assertRaises(ValueError):
            store.log_attempt("late", unit_id=unit["id"])

    def test_end_unit_without_minutes_is_unknown(self):
        unit = store.start_unit("maths", "target")
        done = store.end_unit(unit["id"], recall=2)
        self.assertIsNone(done["actual_min"])
        self.assertIn(store.UNKNOWN_INTERRUPTS, done["notes"] or "")

    def test_guess_is_not_independent(self):
        a = store.log_attempt("猜对的题", guessed=True)
        self.assertFalse(a["independent"])
        self.assertTrue(a["suggest_mistake"])  # 猜对必须入库

    def test_hint_is_not_independent(self):
        a = store.log_attempt("q", hint_level=2)
        self.assertFalse(a["independent"])

    def test_wrong_always_suggests_mistake(self):
        a = store.log_attempt("q", correct=False)
        self.assertFalse(a["independent"])
        self.assertTrue(a["suggest_mistake"])

    def test_unit_requires_target(self):
        with self.assertRaises(ValueError):
            store.start_unit("maths", "   ")

    def test_bad_hint_level(self):
        with self.assertRaises(ValueError):
            store.log_attempt("q", hint_level=9)

    def test_unknown_unit_rejected(self):
        with self.assertRaises(LookupError):
            store.log_attempt("q", unit_id=9999)

    def test_list_units_by_subject(self):
        store.start_unit("maths", "t1")
        store.start_unit("c", "t2", allow_open=True)
        self.assertEqual(len(store.list_units()), 2)
        self.assertEqual(len(store.list_units(subject="c")), 1)

    def test_unit_attempts_are_returned(self):
        u = store.start_unit("c", "指针对数组")
        store.log_attempt("a[i] 等价于？", unit_id=u["id"], topic="指针-数组")
        full = store.get_unit(u["id"])
        self.assertEqual(len(full["attempts"]), 1)
        self.assertEqual(full["attempts"][0]["topic"], "指针-数组")

    def test_search_attempts_by_edge_topic(self):
        u = store.start_unit("c", "值传递")
        store.log_attempt("函数里改不了外部变量", unit_id=u["id"],
                          topic="网络-值传递↔指针", correct=False)
        store.log_attempt("a[i] 与 *(a+i)", unit_id=u["id"], topic="指针-数组")

        res = store.search_attempts(topic="网络-值传递")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["topic"], "网络-值传递↔指针")
        self.assertEqual(store.search_attempts(correct=False)["total"], 1)
        self.assertEqual(store.search_attempts(independent=True)["total"], 1)


class TestPracticeStats(BaseCase):
    """周复盘三指标：独立完成率 / 首次正确率 / 复习准时率。"""

    def test_three_rates(self):
        u = store.start_unit("maths", "t", planned_min=20)
        store.log_attempt("a", unit_id=u["id"], correct=True, first_try=True, can_explain=True)
        store.log_attempt("b", unit_id=u["id"], correct=True, first_try=False, hint_level=1)
        store.log_attempt("c", unit_id=u["id"], correct=False, first_try=False)
        store.end_unit(u["id"], actual_min=20, interrupts=0, recall=3)

        p = store.get_practice_stats(7)
        self.assertEqual(p["units"], 1)
        self.assertEqual(p["attempts"], 3)
        self.assertAlmostEqual(p["independent_rate"], 1 / 3, places=3)
        self.assertAlmostEqual(p["first_try_rate"], 1 / 3, places=3)
        self.assertAlmostEqual(p["explain_rate"], 1 / 3, places=3)
        self.assertEqual(p["clean_streak"], 1)

    def test_open_units_not_counted(self):
        unit = store.start_unit("maths", "open")
        store.log_attempt("only one", unit_id=unit["id"], correct=False)
        p = store.get_practice_stats(7)
        self.assertEqual((p["units"], p["open_units"], p["attempts"]), (0, 1, 0))
        data = analysis.gather(7)
        self.assertEqual((data["practice"]["units"], data["practice"]["open_units"]), (0, 1))
        self.assertEqual(data["practice"]["attempts"], 0)
        self.assertFalse(any("降一档" in a["text"] for a in analysis.actions(data)))

    def test_on_time_rate(self):
        now = int(time.time())
        on_time = store.add_mistake("q1")
        store.update_mistake(on_time["id"], due_at=now - 60)
        store.record_review(on_time["id"], 2)

        late = store.add_mistake("q2")
        store.update_mistake(late["id"], due_at=now - 3 * 86400)
        store.record_review(late["id"], 2)

        p = store.get_practice_stats(30)
        self.assertEqual(p["due_total"], 2)
        self.assertEqual(p["on_time"], 1)
        self.assertAlmostEqual(p["on_time_rate"], 0.5, places=3)

    def test_clean_streak_stops_at_interrupt(self):
        for interrupts in (0, 0, 1, 0):
            u = store.start_unit("maths", "t")
            store.end_unit(u["id"], interrupts=interrupts, recall=2)
        self.assertEqual(store.get_practice_stats(7)["clean_streak"], 1)

    def test_analysis_has_practice_block(self):
        u = store.start_unit("maths", "t")
        store.log_attempt("a", unit_id=u["id"], correct=True, first_try=True)
        store.end_unit(u["id"], actual_min=18, interrupts=0)

        data = analysis.gather()
        self.assertEqual(data["practice"]["units"], 1)
        self.assertEqual(data["practice"]["attempts"], 1)
        payload = analysis.condense(data, analysis.actions(data))
        self.assertIn("practice", payload)
        md = analysis.render(data, analysis.actions(data))
        self.assertIn("练习侧指标", md)

    def test_stats_includes_practice(self):
        store.log_attempt("a", correct=True, first_try=True)
        self.assertIn("practice_30d", store.get_stats())
        self.assertEqual(store.get_stats()["practice_30d"]["attempts"], 1)


class TestStatisticsBoundaries(BaseCase):
    def test_first_try_missing_is_not_in_denominator(self):
        unit = store.start_unit("maths", "target")
        store.log_attempt("known right", unit_id=unit["id"], first_try=True)
        store.log_attempt("known wrong", unit_id=unit["id"], first_try=False)
        store.log_attempt("unknown", unit_id=unit["id"])
        store.end_unit(unit["id"], actual_min=20, interrupts=0)
        stats = store.get_practice_stats(7)
        self.assertEqual((stats["first_try_known"], stats["first_try_missing"]), (2, 1))
        self.assertEqual(stats["first_try_rate"], 0.5)
        self.assertEqual(store.get_unit(unit["id"])["stats"]["first_try_rate"], 0.5)
        data = analysis.gather(7)
        self.assertEqual(data["practice"]["first_try_rate"], 0.5)
        self.assertIn("缺失 1 道", analysis.render(data, analysis.actions(data)))
        store.reset()
        store.log_attempt("only unknown")
        self.assertIsNone(store.get_practice_stats(7)["first_try_rate"])
        self.assertIsNone(analysis.gather(7)["practice"]["first_try_rate"])

    def test_subject_review_and_pending_counts(self):
        ts = int(time.time())
        m = store.add_mistake("m", subject="maths", tags=["m"])
        c = store.add_mistake("c", subject="c", tags=["c"])
        store.record_review(m["id"], 2)
        store.update_mistake(c["id"], due_at=ts - 3 * 86400)
        store.record_review(c["id"], 0)
        for i in range(3):
            store.add_mistake(f"old {i}", subject="maths", due_at=ts - 3 * 86400)
        store.add_mistake("today", subject="maths", due_at=ts)
        archived = store.add_mistake("archived", subject="maths", due_at=ts - 3 * 86400)
        store.archive_mistake(archived["id"])
        suspended = store.add_mistake("suspended", subject="maths", due_at=ts - 3 * 86400)
        store.update_mistake(suspended["id"], state="suspended")
        p = store.get_practice_stats(7, subject="maths")
        self.assertEqual((p["completed_reviews"], p["on_time"], p["due_total"]), (1, 1, 1))
        self.assertEqual((p["due_pending"], p["overdue_pending"]), (4, 3))
        self.assertEqual(store.get_stats("maths")["last_7d"], {"reviews": 1, "accuracy": 1.0})
        self.assertEqual([t["tag"] for t in store.get_stats("maths")["top_tags"]], ["m"])
        self.assertEqual(store.get_practice_stats(7, subject="c")["on_time_rate"], 0.0)
        self.assertEqual(analysis.gather(7)["practice"]["overdue_pending"], 3)

    def test_archived_reviews_excluded_from_stats(self):
        mistake = store.add_mistake("archived after review")
        store.record_review(mistake["id"], 2)
        store.archive_mistake(mistake["id"])
        stats = store.get_stats()
        practice = store.get_practice_stats(30)
        data = analysis.gather(30)
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["last_7d"]["reviews"], 0)
        self.assertEqual(practice["completed_reviews"], 0)
        self.assertEqual(data["weekly"], [])
        self.assertEqual(data["recent"]["reviews"], 0)

    def test_analysis_accepts_explicit_database_and_recent_accuracy(self):
        other = Path(_tmpdir) / "analysis-other.db"
        store.init_db(other)
        mistake = store.add_mistake("other db", subject="maths", db=other)
        store.record_review(mistake["id"], 2, db=other)
        data = analysis.gather(30, db=other)
        self.assertEqual(data["overview"]["total"], 1)
        self.assertEqual(data["database"], str(other.resolve()))
        self.assertEqual(data["recent"], {"reviews": 1, "accuracy": 1.0})

    def test_review_missing_due_date_and_midnight_boundary(self):
        ts = int(time.time())
        item = store.add_mistake("q")
        store.record_review(item["id"], 2)
        with store.session() as conn, store.transaction(conn):
            conn.execute("UPDATE review_log SET due_before = NULL WHERE mistake_id = ?", (item["id"],))
        p = store.get_practice_stats(7)
        self.assertEqual((p["completed_reviews"], p["missing_due_before"], p["due_total"]), (1, 1, 0))
        self.assertIsNone(p["on_time_rate"])
        boundary = store._day_end(ts)
        result = analysis._practice_block([], [], [{"reviewed_at": boundary, "due_before": ts}], 7)
        self.assertEqual(result["on_time"], 0)
        self.assertEqual(result["on_time_rate"], 0.0)

    def test_focus_streak_ignores_open_and_requires_recall(self):
        for recall in (0, 2, 3):
            unit = store.start_unit("maths", "target")
            store.end_unit(unit["id"], interrupts=0, recall=recall)
        store.start_unit("maths", "open")
        p = store.get_practice_stats(7)
        a = analysis.gather(7)["practice"]
        self.assertEqual((p["zero_interrupt_streak"], p["focus_streak"]), (3, 2))
        self.assertEqual((a["zero_interrupt_streak"], a["focus_streak"]), (3, 2))
        unknown = store.start_unit("maths", "unknown", allow_open=True)
        store.end_unit(unknown["id"], recall=3, notes="[interrupts_unknown]")
        p = store.get_practice_stats(7)
        self.assertEqual((p["zero_interrupt_streak"], p["focus_streak"]), (0, 0))
        self.assertEqual(analysis.gather(7)["practice"]["clean_streak"], 0)

    def test_focus_upgrade_requires_six_closed_units_with_recall(self):
        store.add_mistake("q")
        for _ in range(6):
            u = store.start_unit("maths", "target")
            store.end_unit(u["id"], interrupts=0, recall=0)
        data = analysis.gather(7)
        self.assertFalse(any("升级条件" in a["text"] for a in analysis.actions(data)))
        for _ in range(6):
            u = store.start_unit("maths", "target")
            store.end_unit(u["id"], interrupts=0, recall=2)
        data = analysis.gather(7)
        self.assertEqual(data["practice"]["focus_streak"], 6)
        self.assertTrue(any("升级条件" in a["text"] for a in analysis.actions(data)))

    def test_review_attempt_is_atomic_and_links_existing_mistake(self):
        m = store.add_mistake("q", subject="c", topic="pointer")
        u = store.start_unit("maths", "target")
        result = store.review_attempt(m["id"], 1, unit_id=u["id"], correct=True,
                                      guessed=True, first_try=True, can_explain=False)
        self.assertEqual(result["review"]["review_count"], 1)
        self.assertEqual(result["attempt"]["mistake_id"], m["id"])
        self.assertEqual(result["attempt"]["subject"], "c")
        self.assertFalse(result["attempt"]["independent"])
        self.assertFalse(result["attempt"]["suggest_mistake"])
        with store.session() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM review_log").fetchone()[0], 1)
        store.end_unit(u["id"], recall=2)
        self.assertEqual(store.get_practice_stats(7, subject="c")["attempts"], 1)
        with self.assertRaises(ValueError):
            store.review_attempt(m["id"], 2, unit_id=u["id"])
        self.assertEqual(store.get_mistake(m["id"])["review_count"], 1)

    def test_review_attempt_rolls_back_after_review_write_failure(self):
        m = store.add_mistake("q", subject="c")
        u = store.start_unit("c", "target")
        with store.session() as conn:
            conn.execute("CREATE TRIGGER fail_attempt BEFORE INSERT ON attempt BEGIN SELECT RAISE(ABORT, 'forced failure'); END")
        try:
            with self.assertRaises(Exception):
                store.review_attempt(m["id"], 2, unit_id=u["id"])
            self.assertEqual(store.get_mistake(m["id"])["review_count"], 0)
            self.assertEqual(store.review_history(m["id"]), [])
            self.assertEqual(store.get_unit(u["id"])["stats"]["attempts"], 0)
        finally:
            with store.session() as conn:
                conn.execute("DROP TRIGGER fail_attempt")

    def test_match_requires_unique_exact_keyword_and_unreviewed_is_unverified(self):
        points = [
            {"id": "A", "topics": ["函数"]},
            {"id": "B", "topics": ["字符串函数"]},
            {"id": "C", "topics": ["同名"]},
            {"id": "D", "topics": ["同名"]},
        ]
        self.assertEqual(analysis.match_point("函数", points)["id"], "A")
        self.assertEqual(analysis.match_point("函数-原型", points)["id"], "A")
        self.assertIsNone(analysis.match_point("同名", points))
        self.assertIsNone(analysis.match_point("函数-同名", points))
        store.add_mistake("q", subject="maths", topic="导数-链式法则")
        data = analysis.gather()
        point = next(p for p in data["points"] if p["id"] == "M2.2")
        self.assertEqual((point["reviews"], point["verdict"]), (0, "待复习验证"))
        self.assertIsNone(point["zero_rate"])


class TestExportAndBackup(BaseCase):
    """导出（可读、可 diff）与快照（一致、可回滚）两条路径。"""

    # ---------- export_json ----------

    def test_export_metadata_and_tags(self):
        store.add_mistake("求导", subject="maths", tags=["求导", "复合函数"])
        out = Path(_tmpdir) / "e1.json"
        self.assertEqual(store.export_json(out), 1)

        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], store.SCHEMA_VERSION)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["filter"], {"subject": "all", "include_archived": True})
        self.assertEqual(sorted(data["mistakes"][0]["tags"]), ["复合函数", "求导"])
        self.assertIn("exported_at", data)

    def test_export_subject_filter(self):
        store.add_mistake("m1", subject="maths")
        store.add_mistake("m2", subject="c")
        out = Path(_tmpdir) / "e2.json"
        self.assertEqual(store.export_json(out, subject="maths"), 1)

        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["filter"]["subject"], "maths")
        self.assertEqual([m["question"] for m in data["mistakes"]], ["m1"])

    def test_export_can_exclude_archived(self):
        store.add_mistake("live")
        gone = store.add_mistake("gone")
        store.archive_mistake(gone["id"])
        out = Path(_tmpdir) / "e3.json"
        self.assertEqual(store.export_json(out), 2)
        self.assertEqual(store.export_json(out, include_archived=False), 1)

    def test_export_empty_is_valid_json(self):
        out = Path(_tmpdir) / "e4.json"
        self.assertEqual(store.export_json(out), 0)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["mistakes"], [])
        self.assertEqual(data["count"], 0)

    # ---------- backup_db ----------

    def test_backup_is_a_usable_single_file_db(self):
        store.add_mistake("a", subject="maths", tags=["x"])
        store.add_mistake("b", subject="c")
        info = store.backup_db()

        self.assertEqual(info["integrity"], "ok")
        self.assertEqual(info["mistakes"], 2)
        self.assertGreater(info["bytes"], 0)
        # 快照压成单文件，不依赖 -wal/-shm
        self.assertEqual(info["journal_mode"], "delete")
        self.assertFalse(Path(info["path"] + "-wal").exists())

        # 快照本身就能当普通题库打开
        self.assertEqual(store.get_stats(db=info["path"])["total"], 2)
        self.assertEqual(store.search_mistakes("a", db=info["path"])["total"], 1)

    def test_backup_never_overwrites_existing(self):
        store.add_mistake("a")
        dest = Path(_tmpdir) / "dup.db"
        first = store.backup_db(dest)
        second = store.backup_db(dest)
        self.assertNotEqual(first["path"], second["path"])
        self.assertTrue(Path(first["path"]).exists())
        self.assertTrue(Path(second["path"]).exists())

    def test_backup_keep_prunes_to_n(self):
        store.add_mistake("a")
        info = {}
        for _ in range(3):
            info = store.backup_db(keep=2)
        archive = Path(info["path"]).parent
        self.assertLessEqual(len(list(archive.glob("mistakes-*.db"))), 2)
        self.assertTrue(Path(info["path"]).exists())  # 最新那份必须留着

    def test_prune_keeps_newest_by_mtime(self):
        d = Path(_tmpdir) / "prune"
        d.mkdir(parents=True, exist_ok=True)
        names = [
            "mistakes-20260101-000000.db",
            "mistakes-20260202-000000.db",
            "mistakes-20260303-000000.db",
        ]
        for i, name in enumerate(names):
            p = d / name
            p.write_bytes(b"x")
            os.utime(p, (1_000_000_000 + i, 1_000_000_000 + i))

        removed = store.prune_backups(d, 2)
        self.assertEqual(removed, [names[0]])
        self.assertEqual(sorted(p.name for p in d.glob("*.db")), sorted(names[1:]))

    def test_prune_noop_when_keep_zero(self):
        d = Path(_tmpdir) / "prune0"
        d.mkdir(parents=True, exist_ok=True)
        (d / "mistakes-20260101-000000.db").write_bytes(b"x")
        self.assertEqual(store.prune_backups(d, 0), [])
        self.assertEqual(len(list(d.glob("*.db"))), 1)

    def test_backup_refuses_to_overwrite_source(self):
        store.add_mistake("a")
        with self.assertRaises(ValueError):
            store.backup_db(store.db_path())

    def test_backup_empty_db(self):
        info = store.backup_db()
        self.assertEqual(info["mistakes"], 0)
        self.assertEqual(info["integrity"], "ok")


class TestAnalysis(BaseCase):
    """分析层：考点解析、匹配、判定、压缩输出。"""

    FIXTURE = Path(_tmpdir) / "points-fixture"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        maths = cls.FIXTURE / "maths"
        c = cls.FIXTURE / "c"
        maths.mkdir(parents=True, exist_ok=True)
        c.mkdir(parents=True, exist_ok=True)
        (maths / "考点.md").write_text("""# 数学考点

<!-- subject: maths -->
<!-- 列格式：ID | 考点 | 题型 | 考频 | 掌握 | 关联topic -->

| ID | 考点 | 题型 | 考频 | 掌握 | 关联topic |
|---|---|---|---|---|---|
| M2.2 | 克式求导 | 计算 | ★★★ | 🟡 会做 | 导数-链式法则, 链式法则 |
| M4.3 | 分部积分 | 计算 | ★★★ | 🔴 薄弱 | 分部积分 |
| M6.2 | 一阶线性 | 计算 | ★★ | ⬜ 未学 | 微分方程-一阶线性 |
| 合计 | 3 条 | | | | |
""", encoding="utf-8")
        (c / "考点.md").write_text("""# C 考点

<!-- subject: c -->

| ID | 考点 | 题型 | 考频 | 掌握 | 关联topic |
|---|---|---|---|---|---|
| C6.2 | 指针与数组 | 读程序 | ★★★ | 🔴 薄弱 | 指针-数组 |
""", encoding="utf-8")

    def test_parse_points(self):
        pts = analysis.parse_points(root=self.FIXTURE)
        self.assertEqual(set(pts), {"maths", "c"})
        self.assertEqual(len(pts["maths"]), 3)  # "合计" 行被忽略
        self.assertEqual(pts["maths"][0]["mastery"], "会做")  # emoji 被剥掉
        self.assertEqual(pts["maths"][0]["topics"], ["导数-链式法则", "链式法则"])

    def test_real_point_files_parse(self):
        # 真实考点表：只做宽松断言，避免以后改内容就挂
        pts = analysis.parse_points()
        total = sum(len(v) for v in pts.values())
        self.assertGreater(total, 50)
        for items in pts.values():
            for p in items:
                self.assertTrue(p["topics"], f"{p['id']} 没写关联topic，永远匹配不上")

    def test_empty_bank(self):
        data = analysis.gather(root=self.FIXTURE)
        self.assertEqual(data["overview"]["total"], 0)
        act = analysis.actions(data)
        self.assertIn("都是空的", act[0]["text"])
        payload = analysis.condense(data, act)
        self.assertEqual(payload["totals"]["mistakes"], 0)
        self.assertEqual(payload["weak_points"], [])

    def test_match_and_verdict(self):
        rec = store.add_mistake("求导", subject="maths", topic="导数-链式法则")
        store.record_review(rec["id"], 0)
        store.record_review(rec["id"], 0)

        data = analysis.gather(root=self.FIXTURE)
        p = next(x for x in data["points"] if x["id"] == "M2.2")
        self.assertEqual(p["zero"], 2)
        self.assertEqual(p["verdict"], "自评偏高")  # 标"会做"但 0 分 2 次

        payload = analysis.condense(data, analysis.actions(data))
        self.assertEqual(payload["weak_points"][0]["id"], "M2.2")
        self.assertIn("headline", payload)
        self.assertIn("actions", payload)
        self.assertIn("forgetting_curve", payload)

    def test_mastery_unlearned_but_has_mistakes(self):
        store.add_mistake("q", subject="maths", topic="微分方程-一阶线性")
        data = analysis.gather(root=self.FIXTURE)
        p = next(x for x in data["points"] if x["id"] == "M6.2")
        self.assertEqual(p["verdict"], "标未学但有错题")

    def test_unmatched_topic(self):
        store.add_mistake("怪题", subject="maths", topic="没听过的知识点")
        data = analysis.gather(root=self.FIXTURE)
        self.assertEqual(len(data["unmatched"]), 1)
        self.assertEqual(data["points"], [])
        payload = analysis.condense(data, analysis.actions(data))
        self.assertEqual(payload["unmatched"]["count"], 1)

    def test_render_has_sections_and_fences(self):
        store.add_mistake("q", subject="c", topic="指针-数组")
        data = analysis.gather(root=self.FIXTURE)
        md = analysis.render(data, analysis.actions(data))
        self.assertIn("# 错题分析报告", md)
        self.assertIn("遗忘曲线", md)
        self.assertIn("候选行动项", md)
        self.assertEqual(md.count("```") % 2, 0, "代码围栏必须成对")


class TestSdkAdapter(unittest.TestCase):
    """SDK 后端的适配层：wrapper 不能破坏签名，异常要带原文。"""

    def setUp(self) -> None:
        from mistake_bank import mcp_server

        self.mcp = mcp_server
        self.error_cls = mcp_server._tool_error_cls()
        if self.error_cls is None:
            self.skipTest("mcp SDK 未安装")

    def test_wrapper_preserves_signature_and_schema(self):
        import inspect

        t = self.mcp.REGISTRY["add_mistake"]
        wrapped = self.mcp._wrap_for_sdk(t.fn, self.error_cls)

        sig = inspect.signature(wrapped)
        self.assertIn("question", sig.parameters)
        self.assertIn("tags", sig.parameters)

        # schema 必须和包装前完全一致，否则模型拿到的入参说明就废了
        self.assertEqual(self.mcp._introspect(wrapped), t.schema)

    def test_wrapper_converts_exception_with_message(self):
        def boom(x: int) -> int:
            raise LookupError("错题 42 不存在")

        wrapped = self.mcp._wrap_for_sdk(boom, self.error_cls)
        with self.assertRaises(self.error_cls) as ctx:
            wrapped(1)
        self.assertIn("错题 42 不存在", str(ctx.exception))

    def test_wrapper_passes_through_tool_error(self):
        def boom() -> None:
            raise self.error_cls("已经是对的")

        wrapped = self.mcp._wrap_for_sdk(boom, self.error_cls)
        with self.assertRaises(self.error_cls) as ctx:
            wrapped()
        self.assertEqual(str(ctx.exception), "已经是对的")  # 不应被二次包装

    def test_sdk_class_is_detected_when_installed(self):
        found = self.mcp._load_server_class()
        self.assertIsNotNone(found)
        cls, label = found
        self.assertIsInstance(cls, type)
        self.assertTrue(label)


class TestMcpSchema(unittest.TestCase):
    def test_registry_schemas(self):
        from mistake_bank import mcp_server

        self.assertIn("add_mistake", mcp_server.REGISTRY)
        schema = mcp_server.REGISTRY["add_mistake"].schema
        self.assertEqual(schema["type"], "object")
        self.assertIn("question", schema["required"])
        self.assertEqual(schema["properties"]["question"]["type"], "string")
        self.assertEqual(schema["properties"]["difficulty"]["type"], "integer")
        self.assertEqual(schema["properties"]["tags"]["type"], "array")
        # 可选参数不应被标成 required
        self.assertNotIn("answer", schema["required"])

    def test_every_tool_has_description(self):
        from mistake_bank import mcp_server

        for t in mcp_server.REGISTRY.values():
            self.assertTrue(t.description, f"{t.name} 缺少描述")

    def test_analysis_tool_registered(self):
        from mistake_bank import mcp_server

        t = mcp_server.REGISTRY.get("get_analysis")
        self.assertIsNotNone(t)
        self.assertEqual(t.schema["properties"]["days"]["type"], "integer")
        self.assertEqual(t.schema["properties"]["top"]["type"], "integer")
        self.assertEqual(t.schema["required"], [])  # 两个参数都有默认值


    def test_practice_tools_registered(self):
        from mistake_bank import mcp_server

        for name in ("start_unit", "log_attempt", "end_unit",
                     "get_practice_stats", "list_units", "search_attempts"):
            self.assertIn(name, mcp_server.REGISTRY, name)

        schema = mcp_server.REGISTRY["log_attempt"].schema
        self.assertEqual(schema["properties"]["hint_level"]["type"], "integer")
        self.assertEqual(schema["properties"]["guessed"]["type"], "boolean")
        self.assertIn("question", schema["required"])
        self.assertNotIn("unit_id", schema["required"])  # 可以不挂单元


if __name__ == "__main__":
    unittest.main(verbosity=2)
