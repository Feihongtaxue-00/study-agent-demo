"""错题分析：把错题库里的数字变成可执行的结论。

分工原则（很重要，别改成"让模型自己算"）：

    代码负责"算准事实"，模型负责"下判断"。

本模块只产出三类东西：
    1. 确定性统计  —— 正确率、错因分布、遗忘曲线、考点覆盖
    2. 异常清单    —— 卡死题、薄弱考点、自评偏高、未归类 topic
    3. 规则化建议  —— 阈值触发的候选行动项（不是最终决定）

两个出口：
    ``build_report()`` → 写 analysis/report-日期.md（给 Agent 读的长文）
    ``condense()``     → 压缩成 JSON（给 MCP 工具用，省 context）
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from . import store

PROJECT_ROOT = Path(__file__).resolve().parents[1]

MASTERY_EMOJI = ("⬜", "👀", "🟡", "🟢", "🔴")
MASTERY_RANK = {"未学": 0, "见过": 1, "会做": 2, "会讲": 3, "薄弱": 1}

#: 遗忘曲线的间隔分桶（天）。第一段从 0.5 起，排除"首次复习"
FORGET_BUCKETS = [
    (0.5, 1, "0.5–1 天"),
    (1, 3, "1–3 天"),
    (3, 7, "3–7 天"),
    (7, 15, "7–15 天"),
    (15, 30, "15–30 天"),
    (30, float("inf"), "> 30 天"),
]

#: 需要动手的考点判定（其余是"一致 / 待观察 / 无数据"）
ACTIONABLE = ("自评偏高", "持续薄弱", "标未学但有错题")

#: 少于一题/一次就下难度结论会误导；先积累样本。
MIN_RATE_SAMPLE = 5
MIN_PUNCTUALITY_SAMPLE = 5


# --------------------------------------------------------------------------
# 读考点表
# --------------------------------------------------------------------------

def parse_points(root: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """解析所有 `**/考点.md`，返回 {subject: [考点...]}。

    只认第一列是 ID（形如 M5.3 / C6.4）的行，其余表格行忽略 ——
    这样文件里可以放说明表格而不干扰解析。
    """
    base = Path(root) if root else PROJECT_ROOT
    by_subject: dict[str, list[dict[str, Any]]] = {}

    for path in sorted(base.glob("**/考点.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue

        m = re.search(r"<!--\s*subject:\s*([\w-]+)\s*-->", text)
        subject = m.group(1) if m else path.parent.name.lower()

        points: list[dict[str, Any]] = []
        for line in text.splitlines():
            if not line.lstrip().startswith("|"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 6:
                continue
            pid = cells[0]
            if not re.fullmatch(r"[A-Z]\d+(\.\d+)?", pid):
                continue
            mastery = cells[4]
            for ch in MASTERY_EMOJI:
                mastery = mastery.replace(ch, "")
            topics = [t.strip() for t in re.split(r"[,，/]", cells[5]) if t.strip()]
            points.append({
                "id": pid,
                "point": cells[1],
                "qtype": cells[2],
                "freq": cells[3],
                "mastery": mastery.strip(),
                "topics": topics,
                "file": str(path.relative_to(base)),
            })

        if points:
            by_subject.setdefault(subject, []).extend(points)

    return by_subject


_TOPIC_SEPARATORS = re.compile(r"[-—–/、,，↔]+")


def match_point(topic: str | None, points: list[dict[str, Any]]) -> dict[str, Any] | None:
    """先精确匹配 topic；失败时再按常见分隔符拆词，仍要求唯一命中。

    ``循环-边界`` 这类复合 topic 不会再因为考点表只写了 ``循环`` 而丢配；
    如果拆词后命中多个考点，仍判为歧义，交给人工确认。
    """
    raw = (topic or "").strip()
    t = raw.casefold()
    if not t:
        return None
    exact = [p for p in points if any(k.strip().casefold() == t for k in p["topics"])]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None

    parts = [part.strip().casefold()
             for part in _TOPIC_SEPARATORS.split(raw) if part.strip()]
    if len(parts) <= 1:
        return None
    candidates: dict[str, dict[str, Any]] = {}
    for point in points:
        if any(k.strip().casefold() in parts for k in point["topics"]):
            candidates[point["id"]] = point
    return next(iter(candidates.values())) if len(candidates) == 1 else None


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------

def _practice_block(
    units: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    punctuality: list[dict[str, Any]],
    days: int,
    *,
    pending: list[dict[str, Any]] | None = None,
    streak_units: list[dict[str, Any]] | None = None,
    now_ts: int | None = None,
    open_units: int = 0,
) -> dict[str, Any]:
    """练习侧指标；未记录 first_try 的作答单独计数。"""
    n = len(attempts)

    def ratio(key: str) -> float | None:
        return round(sum(1 for a in attempts if a.get(key)) / n, 3) if n else None

    mins = [u["actual_min"] for u in units if u["actual_min"] is not None]
    recalls = [u["recall"] for u in units if u["recall"] is not None]
    zero_streak, focus_streak = store._unit_streaks(streak_units if streak_units is not None else units)
    known = [a for a in attempts if a.get("first_try") is not None]
    timed = [p for p in punctuality if p.get("due_before") is not None]
    on_time = sum(
        1 for p in timed
        if int(p["reviewed_at"]) < store._day_end(int(p["due_before"]))
    )
    current = store.now() if now_ts is None else now_ts
    due_pending = pending or []
    return {
        "window_days": days,
        "units": len(units),
        "open_units": open_units,
        "minutes": round(sum(mins), 1),
        "avg_unit_min": round(sum(mins) / len(mins), 1) if mins else None,
        "interrupts": sum(int(u["interrupts"] or 0) for u in units),
        "avg_recall": round(sum(recalls) / len(recalls), 2) if recalls else None,
        "clean_streak": focus_streak,
        "focus_streak": focus_streak,
        "zero_interrupt_streak": zero_streak,
        "attempts": n,
        "correct": sum(1 for a in attempts if a.get("correct")),
        "independent_rate": ratio("independent"),
        "first_try_known": len(known),
        "first_try_missing": n - len(known),
        "first_try_rate": round(sum(1 for a in known if a["first_try"]) / len(known), 3) if known else None,
        "explain_rate": ratio("can_explain"),
        "hint_rate": round(sum(1 for a in attempts if int(a.get("hint_level") or 0) > 0) / n, 3)
        if n else None,
        "on_time": on_time,
        "due_total": len(timed),
        "completed_reviews": len(punctuality),
        "missing_due_before": len(punctuality) - len(timed),
        "on_time_rate": round(on_time / len(timed), 3) if timed else None,
        "due_pending": len(due_pending),
        "overdue_pending": sum(1 for p in due_pending if current >= store._day_end(int(p["due_at"]))),
    }


def gather(days: int = 30, root: Path | None = None,
           db: str | Path | None = None) -> dict[str, Any]:
    now = store.now()
    since = now - days * 86400
    database = (Path(db).expanduser().resolve() if db is not None
                else store.db_path().resolve())

    with store.session(db) as conn:
        overview = dict(conn.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN due_at <= ? AND state <> 'suspended' THEN 1 ELSE 0 END) AS due,
                      SUM(CASE WHEN state = 'new'      THEN 1 ELSE 0 END) AS new,
                      SUM(CASE WHEN state = 'learning' THEN 1 ELSE 0 END) AS learning,
                      SUM(CASE WHEN state = 'review'   THEN 1 ELSE 0 END) AS reviewing,
                      SUM(CASE WHEN state = 'mastered' THEN 1 ELSE 0 END) AS mastered,
                      SUM(CASE WHEN state = 'lapsed'   THEN 1 ELSE 0 END) AS lapsed,
                      SUM(review_count) AS reviews,
                      SUM(correct_count) AS correct
                 FROM mistake WHERE archived = 0""",
            (now,),
        ).fetchone())

        by_reason = [dict(r) for r in conn.execute(
            """SELECT COALESCE(error_reason,'unknown') AS reason, COUNT(*) AS n
                 FROM mistake WHERE archived = 0
                GROUP BY reason ORDER BY n DESC, reason ASC"""
        )]

        by_subject_state = [dict(r) for r in conn.execute(
            """SELECT subject, state, COUNT(*) AS n FROM mistake
                WHERE archived = 0 GROUP BY subject, state"""
        )]

        mistakes = [dict(r) for r in conn.execute(
            """SELECT id, subject, topic, error_reason, difficulty, state,
                      ease, interval_days, lapses, review_count, correct_count,
                      created_at, due_at
                 FROM mistake WHERE archived = 0"""
        )]

        logs = [dict(r) for r in conn.execute(
            """SELECT l.mistake_id, l.reviewed_at, l.rating,
                      l.interval_before, l.interval_after
                 FROM review_log l JOIN mistake m ON m.id = l.mistake_id
                WHERE m.archived = 0"""
        )]

        units = [dict(r) for r in conn.execute(
            """SELECT id, subject, target, actual_min, interrupts, recall, notes, started_at, ended_at
                 FROM unit WHERE ended_at IS NOT NULL AND started_at >= ?""",
            (since,),
        )]
        open_units = conn.execute(
            """SELECT COUNT(*) AS n FROM unit
                WHERE ended_at IS NULL AND started_at >= ?""",
            (since,),
        ).fetchone()["n"] or 0
        streak_units = [dict(r) for r in conn.execute(
            """SELECT id, started_at, ended_at, interrupts, recall, notes FROM unit
                 WHERE ended_at IS NOT NULL ORDER BY started_at DESC, id DESC"""
        )]

        attempts = [dict(r) for r in conn.execute(
            """SELECT a.unit_id, a.subject, a.topic, a.correct, a.independent, a.first_try,
                      a.can_explain, a.hint_level, a.guessed, a.created_at
                 FROM attempt a LEFT JOIN unit u ON u.id = a.unit_id
                WHERE a.created_at >= ?
                  AND (a.unit_id IS NULL OR u.ended_at IS NOT NULL)""",
            (since,),
        )]

        punctuality = [dict(r) for r in conn.execute(
            """SELECT r.reviewed_at, r.due_before
                 FROM review_log r JOIN mistake m ON m.id = r.mistake_id
                WHERE r.reviewed_at >= ? AND m.archived = 0""",
            (since,),
        )]
        pending = [dict(r) for r in conn.execute(
            """SELECT due_at FROM mistake
                WHERE archived = 0 AND state <> 'suspended' AND due_at <= ?""",
            (now,),
        )]

    # 连续单元跨越统计窗口，其他练习指标只统计窗口内记录。
    practice = _practice_block(units, attempts, punctuality, days,
                               pending=pending, streak_units=streak_units,
                               now_ts=now, open_units=open_units)
    for r in by_reason:
        r["label"] = store.ERROR_REASONS.get(r["reason"], r["reason"])

    # 遗忘曲线：按"复习前的间隔"分桶，看该档位的遗忘率
    buckets = []
    for lo, hi, label in FORGET_BUCKETS:
        rows = [l for l in logs if lo <= (l["interval_before"] or 0) < hi]
        n = len(rows)
        forgot = sum(1 for l in rows if l["rating"] == 0)
        buckets.append({
            "bucket": label, "n": n, "forgot": forgot,
            "forget_rate": round(forgot / n, 3) if n else None,
        })

    # 卡死题：lapses 多，或复习多次仍没过
    leeches = sorted(
        [m for m in mistakes if m["lapses"] >= 2 or (m["review_count"] >= 3 and m["state"] != "mastered")],
        key=lambda m: (m["lapses"], m["review_count"]), reverse=True,
    )[:10]

    # 考点覆盖
    points_by_subject = parse_points(root)
    coverage: dict[str, dict[str, Any]] = {}
    per_mistake_point: dict[int, str] = {}
    unmatched: list[dict[str, Any]] = []

    for m in mistakes:
        p = match_point(m["topic"], points_by_subject.get(m["subject"], []))
        if p is None:
            unmatched.append({"id": m["id"], "subject": m["subject"], "topic": m["topic"]})
            continue
        per_mistake_point[m["id"]] = p["id"]
        c = coverage.setdefault(p["id"], {
            "id": p["id"], "point": p["point"], "mastery": p["mastery"],
            "freq": p["freq"], "n": 0, "_ease": [], "_zero": 0,
        })
        c["n"] += 1
        c["_ease"].append(m["ease"])

    zero_by_point: Counter[str] = Counter()
    reviews_by_point: Counter[str] = Counter()
    for l in logs:
        pid = per_mistake_point.get(l["mistake_id"])
        if pid:
            reviews_by_point[pid] += 1
            if l["rating"] == 0:
                zero_by_point[pid] += 1
    for pid, c in coverage.items():
        c["reviews"] = reviews_by_point[pid]
        c["zero"] = zero_by_point[pid]
        c["zero_rate"] = round(c["zero"] / c["reviews"], 3) if c["reviews"] else None
        c["avg_ease"] = round(sum(c["_ease"]) / len(c["_ease"]), 3) if c["_ease"] else None
        c["verdict"] = _verdict(c)
        c.pop("_ease", None)

    points_out = sorted(
        coverage.values(),
        key=lambda c: (c["zero"], c["n"], -MASTERY_RANK.get(c["mastery"], 0)),
        reverse=True,
    )

    # 周趋势（ISO 周）
    weekly: dict[str, dict[str, int]] = defaultdict(lambda: {"reviews": 0, "correct": 0})
    for l in logs:
        y, w, _ = datetime.fromtimestamp(l["reviewed_at"]).isocalendar()
        wk = f"{y}-W{w:02d}"
        weekly[wk]["reviews"] += 1
        weekly[wk]["correct"] += 1 if l["rating"] >= 2 else 0

    recent_logs = [l for l in logs if l["reviewed_at"] >= since]
    recent_correct = sum(1 for l in recent_logs if l["rating"] >= 2)

    return {
        "generated_at": store.iso(now),
        "database": str(database),
        "window_days": days,
        "overview": overview,
        "by_reason": by_reason,
        "by_subject_state": by_subject_state,
        "forgetting": buckets,
        "leeches": leeches,
        "points": points_out,
        "points_parsed": sum(len(v) for v in points_by_subject.values()),
        "unmatched": unmatched,
        "practice": practice,
        "weekly": [
            {"week": k, "reviews": v["reviews"],
             "accuracy": round(v["correct"] / v["reviews"], 3) if v["reviews"] else None}
            for k, v in sorted(weekly.items())[-8:]
        ],
        "recent": {
            "reviews": len(recent_logs),
            "accuracy": round(recent_correct / len(recent_logs), 3) if recent_logs else None,
        },
    }


def _verdict(c: dict[str, Any]) -> str:
    """考点自评 vs 实际表现。这是最有价值的一列。"""
    n = c["n"]
    rank = MASTERY_RANK.get(c["mastery"], 0)
    if n == 0:
        return "未验证" if rank >= 2 else "无数据"
    if c["mastery"] == "未学":
        return "标未学但有错题"
    if not c.get("reviews"):
        return "待复习验证"
    bad = c["zero"] >= 2 or (c["avg_ease"] or 2.5) < 2.2
    if bad:
        return "自评偏高" if rank >= 2 else "持续薄弱"
    if rank >= 2 and c["zero"] == 0:
        return "一致"
    return "待观察"


# --------------------------------------------------------------------------
# 行动项（规则触发，仅作候选）
# --------------------------------------------------------------------------

def actions(d: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    ov = d["overview"]
    total = ov["total"] or 0
    practice = d.get("practice") or {}

    if not total and not practice.get("attempts"):
        if practice.get("open_units"):
            return [{"level": "P1",
                     "text": "当前有未结束单元。先按 §4.2 收尾；收尾后它的作答才会进入周复盘指标。"}]
        return [{"level": "P0", "text": "错题库和作答记录都是空的：先按 §4 开一个单元，用 `log_attempt` 记题。"}]

    if not total:
        out.append({
            "level": "P1",
            "text": "错题库还是空的。做错和**猜对**的题都要按 §7.2 入库，否则复习队列永远没内容。",
        })

    reviews = ov["reviews"] or 0
    if total and reviews == 0:
        out.append({"level": "P0", "text": "一道题都还没复习过。先跑 `list_due`，否则只有录入没有检验。"})

    # 0) 练习侧：周复盘三指标（agent.md §4.6）
    if practice.get("attempts") or practice.get("units"):
        ir = practice.get("independent_rate")
        ot = practice.get("on_time_rate")
        ft = practice.get("first_try_rate")
        attempts = practice.get("attempts") or 0
        first_known = practice.get("first_try_known") or 0
        if ir is not None and attempts >= MIN_RATE_SAMPLE and ir < 0.5:
            out.append({
                "level": "P0",
                "text": f"独立完成率 {ir:.0%}（{attempts} 道作答）。按 §4.6 应**降一档难度**，"
                        f"而不是多讲 —— 提示用太多说明当前台阶跨大了。",
            })
        if (ot is not None and (practice.get("due_total") or 0) >= MIN_PUNCTUALITY_SAMPLE
                and ot < 0.6):
            out.append({
                "level": "P0",
                "text": f"已完成复习的准时率 {ot:.0%}（{practice['on_time']}/{practice['due_total']}）；"
                        f"当前逾期未完成 {practice.get('overdue_pending', 0)} 道。建议结合积压检查复习量。",
            })
        if (ir is not None and ft is not None and attempts >= MIN_RATE_SAMPLE
                and first_known >= MIN_RATE_SAMPLE
                and ir > 0.8 and ft > 0.7 and not practice.get("first_try_missing")):
            out.append({
                "level": "P2",
                "text": f"独立完成率 {ir:.0%}、首次正确率 {ft:.0%} —— 题目偏简单了，"
                        f"该加变形题（改条件、改边界），而不是加数量。",
            })
        if (practice.get("focus_streak") or 0) >= 6:
            out.append({
                "level": "P1",
                "text": f"连续 {practice['focus_streak']} 个已结束单元零中断且复述正常或更好，"
                        f"满足 时长升级规则 的升级条件：可以把单元长度 +5 分钟（到点仍要停）。",
            })

    # 1) 错因失衡
    if reviews >= 20:
        counts = {r["reason"]: r["n"] for r in d["by_reason"]}
        slip = counts.get("careless", 0) + counts.get("calculation", 0)
        if total and slip / total >= 0.4:
            out.append({
                "level": "P0",
                "text": f"粗心+计算类占 {slip / total:.0%}，说明**不是不会，是过程不设检查**。"
                        f"建议在 §4 单元收尾加一个 30 秒动作：回读符号、系数、格式符。",
            })

    # 2) 薄弱考点：按判定给不同建议
    for p in [q for q in d["points"] if q["verdict"] in ACTIONABLE][:3]:
        head = f"考点 {p['id']}「{p['point']}」"
        detail = f"{p['n']} 道错题、0 分 {p['zero']} 次、平均 EF {p['avg_ease']}"
        if p["verdict"] == "自评偏高":
            out.append({"level": "P0",
                        "text": f"{head}标着「{p['mastery']}」，但实际 {detail}。"
                                f"建议考点表改标 🔴 薄弱，并排进下个单元回炉。"})
        elif p["verdict"] == "持续薄弱":
            out.append({"level": "P0",
                        "text": f"{head}已是薄弱，仍有 {detail}。"
                                f"继续刷同类题收益很低 —— 建议**往前拆前置考点**。"})
        else:
            out.append({"level": "P1",
                        "text": f"{head}标的是「未学」，却有 {p['n']} 道错题。"
                                f"先确认是否真的没学过；学过就应改标「见过」，否则规划会漏掉它。"})

    # 3) 遗忘曲线
    usable = [b for b in d["forgetting"] if b["n"] >= 5 and b["forget_rate"] is not None]
    if usable:
        worst = max(usable, key=lambda b: b["forget_rate"])
        if worst["forget_rate"] >= 0.4:
            out.append({
                "level": "P1",
                "text": f"间隔「{worst['bucket']}」的遗忘率 {worst['forget_rate']:.0%}（{worst['n']} 次）。"
                        f"这一档偏长了，建议把「能答对但要停顿」记 1 而不是 2。",
            })

    # 4) 积压
    due = ov["due"] or 0
    if due >= 10:
        out.append({
            "level": "P1",
            "text": f"当前积压 {due} 道到期。建议开场只清 {min(due, 5)} 道，"
                    f"剩下的按 subject 分批 —— 一次清不完会直接触发「学不下去」。",
        })

    # 5) 归属缺失
    if total >= 5 and len(d["unmatched"]) / total > 0.3:
        out.append({
            "level": "P2",
            "text": f"{len(d['unmatched'])}/{total} 道错题的 topic 匹配不到考点表，"
                    f"分析会失真。建议统一 topic 命名或给考点补关键词。",
        })

    # 6) 卡死题
    stuck = [m for m in d["leeches"] if m["lapses"] >= 3]
    if len(stuck) >= 3:
        out.append({
            "level": "P2",
            "text": f"有 {len(stuck)} 道题忘了 3 次以上。这类题通常不是「难」，是**前置知识缺一块**。"
                    f"建议暂停刷它，回去补对应的考点。",
        })

    return out[:8]


# --------------------------------------------------------------------------
# 出口一：压缩成 JSON（MCP 工具用）
# --------------------------------------------------------------------------

def condense(d: dict[str, Any], act: list[dict[str, str]], top: int = 5) -> dict[str, Any]:
    """把完整分析压成一个够用又不啰嗦的结构，省 context。"""
    top = max(1, min(int(top), 20))
    ov = d["overview"]
    total = ov["total"] or 0
    reviews = ov["reviews"] or 0

    weak = [p for p in d["points"] if p["verdict"] in ACTIONABLE][:top]
    topics = Counter(u["topic"] or "(空)" for u in d["unmatched"])

    return {
        "headline": headline(d),
        "totals": {
            "mistakes": total,
            "due_now": ov["due"] or 0,
            "never_reviewed": ov["new"] or 0,
            "reviews": reviews,
            "accuracy": round((ov["correct"] or 0) / reviews, 3) if reviews else None,
            "window_days": d["window_days"],
            "recent_reviews": d["recent"]["reviews"],
        },
        "practice": d.get("practice", {}),
        "error_mix": [
            {"reason": r["reason"], "label": r["label"], "n": r["n"],
             "pct": round(r["n"] / total, 3) if total else 0}
            for r in d["by_reason"]
        ],
        "forgetting_curve": [
            {"interval": b["bucket"], "n": b["n"], "forgot": b["forgot"],
             "forget_rate": b["forget_rate"],
             "reliable": b["n"] >= 5}
            for b in d["forgetting"] if b["n"] > 0
        ],
        "weak_points": [
            {"id": p["id"], "point": p["point"], "mastery": p["mastery"],
             "verdict": p["verdict"], "mistakes": p["n"],
             "zero_count": p["zero"], "avg_ease": p["avg_ease"]}
            for p in weak
        ],
        "leeches": [
            {"id": m["id"], "subject": m["subject"], "topic": m["topic"],
             "lapses": m["lapses"], "reviews": m["review_count"]}
            for m in d["leeches"][:top]
        ],
        "unmatched": {
            "count": len(d["unmatched"]),
            "top_topics": [{"topic": t, "n": n} for t, n in topics.most_common(top)],
        },
        "points_parsed": d["points_parsed"],
        "actions": act,
        "note": "数字由代码算出，不要重算；一次只采纳 1–2 条行动项，改 agent.md 前需学员确认。",
    }


def headline(d: dict[str, Any]) -> str:
    ov = d["overview"]
    total = ov["total"] or 0
    reviews = ov["reviews"] or 0
    if not total:
        return "题库是空的，还没有可分析的信号。"

    parts = [f"共 {total} 道错题，复习 {reviews} 次"]
    acc = round((ov["correct"] or 0) / reviews, 3) if reviews else None
    if acc is not None:
        parts.append(f"历史正确率 {acc:.0%}")

    weak = [p for p in d["points"] if p["verdict"] in ACTIONABLE]
    if weak:
        parts.append("最该动的是 " + "、".join(f"{p['id']} {p['point']}" for p in weak[:2]))

    bad = [b for b in d["forgetting"] if b["n"] >= 5 and (b["forget_rate"] or 0) >= 0.4]
    if bad:
        worst = max(bad, key=lambda b: b["forget_rate"])
        parts.append(f"间隔 {worst['bucket']} 的遗忘率偏高（{worst['forget_rate']:.0%}）")

    return "；".join(parts) + "。"


# --------------------------------------------------------------------------
# 出口二：渲染 Markdown 长报告（CLI 用）
# --------------------------------------------------------------------------

def render(d: dict[str, Any], act: list[dict[str, str]]) -> str:
    ov = d["overview"]
    total = ov["total"] or 0
    reviews = ov["reviews"] or 0
    L: list[str] = []
    add = L.append
    _sec = [0]

    def H(title: str) -> None:
        """章节号自增，避免条件小节缺失时跳号。"""
        _sec[0] += 1
        add(f"## {_sec[0]}. {title}")

    add(f"# 错题分析报告 · {datetime.fromtimestamp(store.now()).strftime('%Y-%m-%d')}")
    add("")
    add(f"> 生成于 {d['generated_at']} ｜ 数据源 `{d.get('database', 'data/mistakes.db')}` "
        f"｜ 统计窗口 {d['window_days']} 天")
    add(">")
    add("> **本文件是给 Agent 读的**，不是给学员的汇报。改动教学策略前必须先让学员确认，")
    add("> 改完在 `agent.md` 的版本记录里记一个版本号。")
    add("")

    add("## 0. 一句话")
    add("")
    add(headline(d))
    add("")

    acc = round((ov["correct"] or 0) / reviews, 3) if reviews else None
    H("总览")
    add("")
    add("| 指标 | 值 |")
    add("|---|---|")
    add(f"| 错题总数 | {total} |")
    add(f"| 当前到期 | {ov['due'] or 0} |")
    add(f"| 未复习过 | {ov['new'] or 0} |")
    add(f"| 复习中 / 已掌握 | {ov['reviewing'] or 0} / {ov['mastered'] or 0} |")
    add(f"| 忘记过（lapsed） | {ov['lapsed'] or 0} |")
    add(f"| 累计复习 | {reviews} |")
    add(f"| 历史正确率 | {'—' if acc is None else format(acc, '.1%')} |")
    add(f"| 近 {d['window_days']} 天 | {d['recent']['reviews']} 次复习 |")
    add("")

    pr = d.get("practice") or {}
    if pr.get("units") or pr.get("attempts") or pr.get("completed_reviews") or pr.get("due_pending"):
        H("练习侧指标（周复盘只看这三个）")
        add("")
        add(f"> 近 {pr.get('window_days')} 天：{pr.get('units', 0)} 个已完成单元 / "
            f"{pr.get('minutes', 0)} 分钟 / 平均 {pr.get('avg_unit_min') or '—'} 分钟；"
            f"另有 {pr.get('open_units', 0)} 个未结束单元（不计入时长与单元数）。")
        add(f"> 连续 {pr.get('focus_streak', 0)} 个已结束单元零中断且复述正常或更好（≥6 可升级时长）。")
        add("")

        def _p(v: Any) -> str:
            return "—" if v is None else f"{v:.0%}"

        ir, ft, ot = pr.get("independent_rate"), pr.get("first_try_rate"), pr.get("on_time_rate")
        add("| 指标 | 值 | 阈值 | 结论 |")
        add("|---|---|---|---|")
        add(f"| 独立完成率 | {_p(ir)} | < 50% 降难度 | "
            f"{'无数据' if ir is None else '偏低，降一档' if ir < 0.5 else '正常'} |")
        add(f"| 首次正确率（已记录） | {_p(ft)} | 连续两周不涨就换题型 | "
            f"{'无数据' if ft is None else '数据不全，继续观察' if pr.get('first_try_missing') else '继续观察'} |")
        add(f"| 已完成复习准时率 | {_p(ot)} | < 60% 检查复习量 | "
            f"{'无数据' if ot is None else '偏低，检查复习量' if ot < 0.6 else '继续观察'} |")
        add("")
        add(f"> 首次作答有记录 {pr.get('first_try_known', 0)} 道，缺失 {pr.get('first_try_missing', 0)} 道；"
            f"已完成复习 {pr.get('completed_reviews', 0)} 次，其中到期时间缺失 {pr.get('missing_due_before', 0)} 次。")
        add(f"> 当前到期未完成 {pr.get('due_pending', 0)} 道，其中已过到期日 {pr.get('overdue_pending', 0)} 道。")
        add(f"> 能讲清理由（「会讲」的唯一判据）的比例 {_p(pr.get('explain_rate'))}；"
            f"用过提示的比例 {_p(pr.get('hint_rate'))}。")
        add("")

    H("错因分布")
    add("")
    if d["by_reason"]:
        labels = [r["label"] for r in d["by_reason"]]
        vals = [r["n"] for r in d["by_reason"]]
        add("```mermaid")
        add("xychart-beta")
        add('    title "错因分布"')
        add("    x-axis [" + ", ".join(f'"{x}"' for x in labels) + "]")
        add(f'    y-axis "题数" 0 --> {max(vals) + 1}')
        add("    bar [" + ", ".join(str(v) for v in vals) + "]")
        add("```")
        add("")
        add("| 错因 | 题数 | 占比 |")
        add("|---|---|---|")
        for r in d["by_reason"]:
            add(f"| {r['label']} | {r['n']} | {r['n'] / total:.0%} |")
    else:
        add("（无数据）")
    add("")

    H("学科 × 状态")
    add("")
    if d["by_subject_state"]:
        states = ["new", "learning", "review", "lapsed", "mastered", "suspended"]
        grid = {(r["subject"], r["state"]): r["n"] for r in d["by_subject_state"]}
        subjects = sorted({r["subject"] for r in d["by_subject_state"]})
        add("| 学科 | " + " | ".join(states) + " | 合计 |")
        add("|---" * (len(states) + 2) + "|")
        for s in subjects:
            row = [grid.get((s, st), 0) for st in states]
            add(f"| {s} | " + " | ".join(str(x) for x in row) + f" | {sum(row)} |")
    else:
        add("（无数据）")
    add("")

    H("遗忘曲线")
    add("")
    add("> 按「两次复习之间隔了多久」分桶，看每档有多少次是**完全忘了**（评分 0）。")
    add("> 这是判断「间隔是否排得太长」的唯一硬证据。")
    add("")
    add("| 复习时间间隔 | 次数 | 忘了 | 遗忘率 |")
    add("|---|---|---|---|")
    for b in d["forgetting"]:
        rate = "—" if b["forget_rate"] is None else f"{b['forget_rate']:.0%}"
        mark = " *" if 0 < b["n"] < 5 else ""
        add(f"| {b['bucket']} | {b['n']} | {b['forgot']} | {rate}{mark} |")
    add("")
    add("> `*` = 样本不足 5 次，仅供参考，不要据此调间隔。")
    add("")

    H("考点覆盖（自评 vs 实际）")
    add("")
    if d["points"]:
        add("| ID | 考点 | 自评 | 错题 | 复习次数 | 0分次数 | 平均EF | 判定 |")
        add("|---|---|---|---|---|---|---|---|")
        for p in d["points"][:15]:
            flag = "🔴" if p["verdict"] in ACTIONABLE else ""
            add(f"| {p['id']} | {p['point']} | {p['mastery']} | {p['n']} | {p['reviews']} | "
                f"{p['zero']} | {p['avg_ease']} | {flag}{p['verdict']} |")
        add("")
        add("> 「自评偏高」= 考点表标着会做/会讲但错题证明不是；「持续薄弱」= 已经标薄弱还错；")
        add("> 「标未学但有错题」= 规划漏了这一块。**这三类都是该动手的地方。**")
    else:
        add("（没有错题能匹配到考点，检查 topic 命名）")
    add("")

    H("卡死题 Top")
    add("")
    if d["leeches"]:
        add("| ID | 学科 | 知识点 | 忘记次数 | 复习次数 | 状态 |")
        add("|---|---|---|---|---|---|")
        for m in d["leeches"]:
            add(f"| #{m['id']} | {m['subject']} | {m['topic'] or '—'} | "
                f"{m['lapses']} | {m['review_count']} | {m['state']} |")
    else:
        add("（没有反复忘的题）")
    add("")

    if d["unmatched"]:
        H("归属不明的 topic")
        add("")
        add(f"共 {len(d['unmatched'])} 道，建议补考点关键词或统一命名：")
        add("")
        names = Counter(u["topic"] or "(空)" for u in d["unmatched"])
        add("| topic | 题数 |")
        add("|---|---|")
        for name, n in names.most_common(10):
            add(f"| {name} | {n} |")
        add("")

    if d["weekly"]:
        H("每周正确率")
        add("")
        pts = [w for w in d["weekly"] if w["accuracy"] is not None]
        if len(pts) >= 2:
            add("```mermaid")
            add("xychart-beta")
            add('    title "每周正确率"')
            add("    x-axis [" + ", ".join(f'"{w["week"]}"' for w in pts) + "]")
            add('    y-axis "正确率 %" 0 --> 100')
            add("    line [" + ", ".join(str(round(w["accuracy"] * 100)) for w in pts) + "]")
            add("```")
            add("")
        add("| 周 | 复习次数 | 正确率 |")
        add("|---|---|---|")
        for w in d["weekly"]:
            a = "—" if w["accuracy"] is None else f"{w['accuracy']:.0%}"
            add(f"| {w['week']} | {w['reviews']} | {a} |")
        add("")

    H("候选行动项（需要学员确认）")
    add("")
    if act:
        for i, a in enumerate(act, 1):
            add(f"{i}. **[{a['level']}]** {a['text']}")
    else:
        add("（未触发任何规则，数据量可能还不够）")
    add("")
    add("---")
    add("")
    add("**怎么用这份报告**：挑 1–2 条行动项 → 说清「改哪一节、改成什么」 → ")
    add("学员点头 → 改 `agent.md` → 在版本记录里记版本。不要一次改五条，改了也执行不下去。")
    add("")

    return "\n".join(L)


def build_report(days: int = 30, out_dir: str | Path | None = None,
                 write_json: bool = True, root: Path | None = None,
                 db: str | Path | None = None) -> dict[str, Any]:
    """生成 Markdown 报告（可选 JSON），返回 {md_path, json_path, data, actions}。"""
    data = gather(days, root, db=db)
    act = actions(data)

    outdir = Path(out_dir) if out_dir else PROJECT_ROOT / "analysis"
    outdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d")

    md_path = outdir / f"report-{stamp}.md"
    md_path.write_text(render(data, act), encoding="utf-8")

    json_path = None
    if write_json:
        json_path = outdir / f"report-{stamp}.json"
        json_path.write_text(
            json.dumps({"actions": act, **data}, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )

    return {"md_path": md_path, "json_path": json_path, "data": data, "actions": act}
