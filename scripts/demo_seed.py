"""生成一份**虚构的**演示数据。

用法：
    python scripts/demo_seed.py            # 首次生成
    python scripts/demo_seed.py --force    # 清掉 demo 库后重来

只写 data/mistakes.db、data/lesson-bank.json 和少量快照；
不会碰你的真实题库（除非你显式把 --db 指向它）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mistake_bank import lesson, store  # noqa: E402

DAY = 86400


def _ago(days: float) -> int:
    return int(time.time() - days * DAY)


def _insert_reviews(conn: sqlite3.Connection, mistake_id: int,
                    reviews: list[tuple[float, int]], created_at: int) -> None:
    """按时间顺序写 review_log，并让调度字段与最后一条记录一致。"""
    state, ease, interval, reps, lapses = "new", 2.5, 0.0, 0, 0
    due_before = created_at
    last_reviewed = None
    for days_ago, rating in reviews:
        reviewed_at = _ago(days_ago)
        before_state, before_interval = state, interval
        ease, interval, reps, lapses, state = store.schedule(
            ease, interval, reps, lapses, state, rating)
        due_after = reviewed_at + int(round(interval * DAY))
        conn.execute(
            """INSERT INTO review_log
                   (mistake_id, reviewed_at, rating, state_before, state_after,
                    interval_before, interval_after, ease_after, due_after, due_before,
                    duration_ms, note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mistake_id, reviewed_at, rating, before_state, state,
             before_interval, interval, ease, due_after, due_before, None, None),
        )
        due_before = due_after
        last_reviewed = reviewed_at
    conn.execute(
        """UPDATE mistake
              SET state = ?, ease = ?, interval_days = ?, repetitions = ?,
                  lapses = ?, due_at = ?, last_reviewed_at = ?,
                  review_count = ?, correct_count = ?, updated_at = ?
            WHERE id = ?""",
        (state, ease, interval, reps, lapses, due_before, last_reviewed,
         len(reviews), sum(1 for _, r in reviews if r >= 2), created_at, mistake_id),
    )


def seed(db: Path) -> None:
    now = int(time.time())

    # ------------------------------------------------------------
    # 错题（10 道在用 + 1 道已归档）
    # 字段顺序：题干 / 答案 / 我的答案 / 错因 / 标签 / 难度 / 创建于 / 复习序列 / 最终到期偏移
    # 复习序列：(几天前, 评分 0-3)；最终到期偏移：正数=未来，负数=已逾期
    # ------------------------------------------------------------
    items = [
        dict(
            subject="maths",
            topic="分部积分",
            question=r"求 $\int x e^x\,dx$。",
            answer=r"$e^x(x-1)+C$",
            my_answer=r"$e^x(x+1)+C$",
            error_reason="method",
            tags=["分部积分", "不定积分"],
            difficulty=4,
            created_days=6,
            reviews=[(6, 1), (5, 2)],
            due_offset=-0.04,
        ),
        dict(
            subject="c",
            topic="值传递",
            question="`void swap(int a, int b)` 为什么改不了调用方的变量？",
            answer="形参是实参的副本；要改外部变量必须传地址（`int *`）并在函数内解引用。",
            my_answer="因为函数里的 a、b 是局部变量，函数结束就没了。",
            error_reason="concept",
            tags=["值传递", "指针作参数"],
            difficulty=3,
            created_days=5,
            reviews=[(5, 0), (4, 2)],
            due_offset=-0.08,
        ),
        dict(
            subject="maths",
            topic="变上限积分",
            question=r"$\Phi(x)=\int_0^{x^2} f(t)\,dt$，求 $\Phi'(x)$。",
            answer=r"$\Phi'(x)=2x\,f(x^2)$",
            my_answer=r"$f(x^2)$",
            error_reason="concept",
            tags=["变上限积分", "链式法则"],
            difficulty=4,
            created_days=3,
            reviews=[(3, 1)],
            due_offset=-0.02,
        ),
        dict(
            subject="maths",
            topic="分部积分",
            question=r"求 $\int x\ln x\,dx$。",
            answer=r"$\frac{x^2}{2}\ln x-\frac{x^2}{4}+C$",
            my_answer=r"$\frac{x^2}{2}\ln x-\frac{x^2}{2}+C$",
            error_reason="calculation",
            tags=["分部积分", "对数函数"],
            difficulty=3,
            created_days=2,
            reviews=[],
            due_offset=-0.01,
        ),
        dict(
            subject="maths",
            topic="微分方程-可分离变量",
            question=r"解 $y'=xy$，且 $y(0)=1$。",
            answer=r"$y=e^{x^2/2}$",
            my_answer=r"$y=Ce^{x^2/2}$，但没有代初值。",
            error_reason="method",
            tags=["微分方程", "可分离变量"],
            difficulty=3,
            created_days=8,
            reviews=[(8, 2), (7, 3)],
            due_offset=6,
        ),
        dict(
            subject="c",
            topic="数组-初始化",
            question="`int a[5]={1,2,3};` 则 `a[3]` 和 `a[4]` 分别是多少？",
            answer="都是 0（未显式初始化的元素补 0）。",
            my_answer="不确定，可能是随机值。",
            error_reason="careless",
            tags=["数组", "初始化"],
            difficulty=2,
            created_days=4,
            reviews=[(3, 2)],
            due_offset=1,
        ),
        dict(
            subject="c",
            topic="字符指针",
            question=r"""`char *s = "abc"; s[0] = 'A';` 合法吗？""",
            answer='不合法（未定义行为）：字符串常量通常在只读区。应使用 `char s[] = "abc";`。',
            my_answer="合法，等价于修改字符数组。",
            error_reason="concept",
            tags=["字符指针", "字符串常量"],
            difficulty=4,
            created_days=3,
            reviews=[],
            due_offset=-0.03,
        ),
        dict(
            subject="c",
            topic="循环-边界",
            question="`for (i = 0; i <= n; i++)` 遍历长度为 n 的数组，有什么问题？",
            answer="会访问 `a[n]`，越界；循环条件应为 `i < n`。",
            my_answer="没问题，正好遍历 n+1 次。",
            error_reason="careless",
            tags=["循环", "边界"],
            difficulty=2,
            created_days=7,
            reviews=[(6, 2), (5, 2)],
            due_offset=4,
        ),
        dict(
            subject="c",
            topic="结构体-指针",
            question="结构体指针 `p->x` 与 `(*p).x` 是什么关系？",
            answer="完全等价；`->` 是「解引用并取成员」的简写。",
            my_answer="`p->x` 是取 x 的地址。",
            error_reason="concept",
            tags=["结构体", "指针"],
            difficulty=3,
            created_days=6,
            reviews=[(6, 1), (5, 2)],
            due_offset=2,
        ),
        dict(
            subject="maths",
            topic="中值定理",
            question="罗尔定理的三个条件分别是什么？少一个会怎样？",
            answer="闭区间连续、开区间可导、端点函数值相等；少一个结论可能不成立（需举反例）。",
            my_answer="只要连续且可导就行。",
            error_reason="concept",
            tags=["中值定理", "罗尔定理"],
            difficulty=4,
            created_days=9,
            reviews=[(8, 0), (7, 1)],
            due_offset=-1,
        ),
    ]

    created: list[tuple[int, dict]] = []
    for item in items:
        created_at = _ago(item["created_days"])
        rec = store.add_mistake(
            item["question"],
            answer=item["answer"],
            subject=item["subject"],
            topic=item["topic"],
            my_answer=item["my_answer"],
            error_reason=item["error_reason"],
            difficulty=item["difficulty"],
            tags=item["tags"],
            due_at=created_at,
            db=db,
        )
        created.append((int(rec["id"]), item))

    # 一道已归档的题，用来演示 archive 过滤
    archived = store.add_mistake(
        "`sizeof(a)` 在函数参数里为什么变成 8？",
        answer="数组作参数会退化为指针，`sizeof` 得到的是指针大小。",
        subject="c",
        topic="数组作参数",
        my_answer="以为还是整个数组的大小。",
        error_reason="concept",
        difficulty=3,
        tags=["数组作参数", "sizeof"],
        db=db,
    )
    store.archive_mistake(int(archived["id"]), True, db=db)

    conn = store.connect(db)
    conn.executescript(lesson._CHECKPOINT_SQL)
    for mid, item in created:
        _insert_reviews(conn, mid, item["reviews"], _ago(item["created_days"]))
        due = int(time.time() + item["due_offset"] * DAY)
        conn.execute(
            "UPDATE mistake SET due_at = ?, updated_at = ? WHERE id = ?",
            (due, max(_ago(item["created_days"]), now - 60), mid),
        )
    conn.execute(
        "UPDATE mistake SET created_at = ?, updated_at = ? WHERE id = ?",
        (_ago(10), _ago(10), int(archived["id"])),
    )

    # ------------------------------------------------------------
    # 单元与作答
    # ------------------------------------------------------------
    unit1_start = _ago(2.0)
    unit2_start = _ago(1.0)
    unit3_start = now - 30 * 60

    units = [
        # id, subject, target, actual_min, interrupts, recall, started_at, ended_at, notes
        (1, "maths", "分部积分的选 u 策略：先判该不该分部，再用 LIATE", 22.0, 0, 2,
         unit1_start, unit1_start + 22 * 60, None),
        (2, "c", "值传递与指针作参数：为什么 swap(int,int) 改不了外部变量", 18.0, 1, 1,
         unit2_start, unit2_start + 18 * 60, None),
        (3, "maths", "变上限积分求导：上限是 x² 时多出来的因子", None, 0, None,
         unit3_start, None, None),
    ]
    for uid, subject, target, actual, interrupts, recall, started, ended, notes in units:
        conn.execute(
            """INSERT INTO unit(id, subject, target, planned_min, actual_min, interrupts,
                                recall, story, notes, started_at, ended_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, subject, target, 20, actual, interrupts, recall, None, notes,
             started, ended, started),
        )

    attempts = [
        # unit_id, subject, topic, question, correct, hint, guessed, first_try,
        # can_explain, mistake_id, error_reason, minutes_after_start
        (1, "maths", "分部积分", r"推导 $\int x e^x\,dx$ 的分部过程", 1, 1, 0, 0, 1, 1, None, 3),
        (1, "maths", "分部积分", r"$\int x\cos x\,dx$ 该选谁作 $u$？", 1, 0, 0, 1, 1, None, None, 8),
        (1, "maths", "分部积分", r"$\int \ln x\,dx$ 该选谁作 $u$？", 1, 1, 0, 0, 0, None, None, 12),
        (1, "maths", "分部积分", r"完整计算 $\int x\ln x\,dx$", 0, 1, 0, 1, 0, 4, "calculation", 17),
        (2, "c", "值传递", "画内存图解释 `swap(int a,int b)` 为什么改不了外部变量", 1, 1, 0, 1, 1, 2, None, 4),
        (2, "c", "值传递", "手写 `void swap(int *a,int *b)`", 0, 2, 0, 0, 0, 2, "concept", 11),
        (2, "c", "值传递", "判断：函数内改形参，能否影响调用方？", 1, 0, 0, 1, 1, None, None, 15),
        (3, "maths", "变上限积分", r"$\Phi(x)=\int_0^x f(t)dt$，求 $\Phi'(x)$", 1, 0, 0, 1, 1, None, None, 5),
        (3, "maths", "变上限积分", r"把上限换成 $x^2$，再求导", 0, 1, 0, 0, 0, 3, "concept", 12),
    ]
    for (uid, subject, topic, question, correct, hint, guessed, first_try,
         can_explain, mistake_id, error_reason, offset) in attempts:
        started = {1: unit1_start, 2: unit2_start, 3: unit3_start}[uid]
        independent = 1 if (correct and hint == 0 and not guessed) else 0
        conn.execute(
            """INSERT INTO attempt
                   (unit_id, subject, topic, question, correct, hint_level, guessed,
                    independent, first_try, can_explain, rating, mistake_id,
                    error_reason, duration_ms, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, subject, topic, question, correct, hint, guessed, independent,
             first_try, can_explain, None, mistake_id, error_reason, None,
             started + offset * 60),
        )

    # ------------------------------------------------------------
    # 课堂检查点与同步状态
    # ------------------------------------------------------------
    checkpoints = [
        # unit_id, progress, blocker, next_step, network, status, synced_at, updated_at
        (1,
         "手推了 ∫x·e^x dx；做了 4 题，独立做对 2 题，2 题用了提示",
         "选完 u 后，dv 里还剩一个不好处理的因子",
         "从 ∫x·ln x dx 开始，先只选 u，不算完",
         "乘积求导 ↔ 分部积分：能说出公式，推导要提示",
         "completed", unit1_start + 22 * 60 + 60, unit1_start + 22 * 60),
        (2,
         "画了内存图；做了 3 题，独立 1 题；能说出「副本」，但写 swap 还要提示",
         "指针作参数时，函数体内外的地址/值对应关系还会绕",
         "不给代码，手写 void swap(int *a, int *b)",
         "值传递 ↔ 指针：能讲一半，举不出反例",
         "partial", unit2_start + 18 * 60 + 60, unit2_start + 18 * 60),
        (3,
         "已复习基本形式；复合上限刚讲，还没手写",
         "链式因子 2x 从哪来",
         "从上限 x² 的题续，先画复合结构",
         "变上限积分 ↔ 链式法则：还没验证",
         "active", None, now - 10 * 60),
    ]
    for uid, progress, blocker, next_step, network, status, synced_at, updated_at in checkpoints:
        conn.execute(
            """INSERT INTO lesson_checkpoint
                   (unit_id, progress, blocker, next_step, network, homework,
                    plan_item, last_answer, last_feedback, status, synced_at,
                    sync_error, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, progress, blocker, next_step, network, None, None, None, None,
             status, synced_at, None, updated_at),
        )
    conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 study-agent demo 示例数据")
    ap.add_argument("--db", default=None, help="数据库路径（默认 data/mistakes.db）")
    ap.add_argument("--force", action="store_true", help="删除已有 demo 库并重建")
    args = ap.parse_args(argv)

    db = Path(args.db).expanduser().resolve() if args.db else (ROOT / "data" / "mistakes.db")
    marker = ROOT / "data" / "lesson-bank.json"

    if db.exists():
        if not args.force:
            print(f"数据库已存在：{db}")
            print("想重建示例数据请加 --force（只会删除这个 demo 库，不会动 data/archive）。")
            return 1
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db) + suffix)
            if p.exists():
                p.unlink()
        print(f"已删除旧 demo 库：{db}")

    db.parent.mkdir(parents=True, exist_ok=True)
    store.init_db(db)
    seed(db)
    with sqlite3.connect(db) as conn:
        created = conn.execute("SELECT value FROM meta WHERE key='created_at'").fetchone()[0]

    marker.write_text(json.dumps({"created_at": created}, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")

    with sqlite3.connect(db) as conn:
        mistakes = conn.execute("SELECT COUNT(*) FROM mistake").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM mistake WHERE archived=0").fetchone()[0]
        units = conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0]
        open_units = conn.execute("SELECT COUNT(*) FROM unit WHERE ended_at IS NULL").fetchone()[0]
        reviews = conn.execute("SELECT COUNT(*) FROM review_log").fetchone()[0]

    print(f"已生成示例库：{db}")
    print(f"  错题 {mistakes} 道（在用 {active}，已归档 {mistakes - active}）")
    print(f"  单元 {units} 个（已完成 {units - open_units}，进行中 {open_units}）")
    print(f"  复习记录 {reviews} 条")
    print("\n下一步：")
    print("  python -m mistake_bank.cli stats")
    print("  python -m mistake_bank.lesson status")
    print("  python scripts/demo_tour.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
