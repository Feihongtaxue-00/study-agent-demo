"""命令行工具：不挂 MCP 也能直接管错题库（也方便你验证库是不是通的）。

    python -m mistake_bank.cli init
    python -m mistake_bank.cli add "求 y=sin(2x) 的导数" -s maths -t 导数 --tags 求导,复合函数
    python -m mistake_bank.cli due
    python -m mistake_bank.cli review 1 2
    python -m mistake_bank.cli stats
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import store
from .stdio import configure_utf8_stdio


def _fmt_ts(ts: Any) -> str:
    return store.iso(ts) or "-"


def _print_table(rows: list[dict[str, Any]], columns: list[tuple[str, str]]) -> None:
    if not rows:
        print("(空)")
        return
    widths: dict[str, int] = {}
    for key, title in columns:
        cell_widths = [len(str(r.get(key, ""))) for r in rows] + [len(title)]
        widths[key] = min(max(cell_widths), 40)
    header = "  ".join(title.ljust(widths[key]) for key, title in columns)
    print(header)
    print("-" * len(header))
    for r in rows:
        cells = []
        for key, _ in columns:
            text = str(r.get(key, "")).replace("\n", " ")
            if len(text) > widths[key]:
                text = text[: widths[key] - 1] + "…"
            cells.append(text.ljust(widths[key]))
        print("  ".join(cells))


def cmd_init(args: argparse.Namespace) -> int:
    path = store.init_db(args.db)
    stats = store.get_stats(db=args.db)
    print(f"数据库已就绪: {path}")
    print(f"schema 版本 {store.SCHEMA_VERSION}，现有错题 {stats['total']} 道")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    tags = [t for t in (args.tags or "").split(",") if t.strip()]
    rec = store.add_mistake(
        args.question,
        answer=args.answer or "",
        subject=args.subject,
        topic=args.topic,
        my_answer=args.my_answer,
        error_reason=args.error_reason,
        notes=args.notes,
        source=args.source,
        difficulty=args.difficulty,
        tags=tags,
        db=args.db,
    )
    print(f"已录入 #{rec['id']}  [{rec['subject']}] {rec['question'][:50]}")
    return 0


def cmd_due(args: argparse.Namespace) -> int:
    res = store.list_due(args.limit, subject=args.subject, db=args.db)
    print(f"到期 {res['total_due']} 道，显示前 {res['count']} 道：")
    _print_table(res["items"], [
        ("id", "ID"), ("subject", "学科"), ("topic", "知识点"),
        ("question", "题干"), ("interval_days", "间隔(天)"), ("due_at_iso", "到期"),
    ])
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    res = store.record_review(args.mistake_id, args.rating, note=args.note, db=args.db)
    print(f"#{res['id']} 评分 {res['rating']}={res['rating_label']}")
    print(f"状态 {res['state']}，下次间隔 {res['interval_days']:.2f} 天，到期 {res['due_at_iso']}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    s = store.get_stats(args.subject, db=args.db)
    print(f"总题数 {s['total']}  今日到期 {s['due_now']}  已掌握 {s['mastered']}  累计复习 {s['review_count']}")
    if s["accuracy"] is not None:
        line = f"历史正确率 {s['accuracy']:.1%}"
        if s["last_7d"]["accuracy"] is not None:
            line += (f"   近 7 天 {s['last_7d']['reviews']} 次 / "
                     f"正确率 {s['last_7d']['accuracy']:.1%}")
        print(line)
    print("\n[学科]")
    _print_table(s["by_subject"], [("subject", "学科"), ("total", "总数"), ("due", "到期"),
                                   ("reviewing", "复习中"), ("avg_ease", "难度因子")])
    print("\n[错因]")
    _print_table(s["by_error_reason"], [("label", "错因"), ("n", "数量")])
    print("\n[薄弱知识点]")
    _print_table(s["weak_topics"], [("topic", "知识点"), ("n", "题数"), ("lapses", "忘记次数")])
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    res = store.search_mistakes(args.query, subject=args.subject, tags=args.tags,
                                limit=args.limit, order_by=args.order_by, db=args.db)
    print(f"命中 {res['total']} 道，显示 {res['count']} 道：")
    _print_table(res["items"], [("id", "ID"), ("subject", "学科"), ("topic", "知识点"),
                                ("question", "题干"), ("state", "状态")])
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    rec = store.get_mistake(args.mistake_id, db=args.db)
    if rec is None:
        print(f"错题 {args.mistake_id} 不存在", file=sys.stderr)
        return 1
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    n = store.export_json(
        args.path, subject=args.subject, include_archived=not args.no_archived, db=args.db
    )
    scope = f"（{args.subject}）" if args.subject else ""
    print(f"已导出 {n} 道错题{scope} -> {args.path}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    u = store.start_unit(args.subject, args.target, planned_min=args.minutes,
                         allow_open=args.allow_open, db=args.db)
    print(f"单元 #{u['id']} 开始 · {u['subject']} · 计划 {u['planned_min']} 分钟")
    print(f"靶点：{u['target']}")
    print(f"提示：结束用 `end {u['id']} -m 20 -i 0 -r 2`（-m 分钟 -i 中断 -r 复述）")
    return 0


def cmd_attempt(args: argparse.Namespace) -> int:
    a = store.log_attempt(
        args.question,
        unit_id=args.unit,
        subject=args.subject,
        topic=args.topic,
        correct=not args.wrong,
        hint_level=args.hint,
        guessed=args.guessed,
        first_try=None if args.first is None else args.first,
        can_explain=None if args.explain is None else args.explain,
        error_reason=args.error_reason,
        duration_ms=args.ms,
        db=args.db,
    )
    flags = [
        "对" if a["correct"] else "错",
        "独立" if a["independent"] else "非独立",
    ]
    if a["guessed"]:
        flags.append("猜对")
    if a["hint_level"]:
        flags.append(f"提示L{a['hint_level']}")
    print(f"#{a['id']} {'/'.join(flags)}  {a['question'][:40]}")
    if a["suggest_mistake"]:
        print("→ 按 §7.2 走确认卡片后 add_mistake（猜对也必须入库）")
    return 0


def cmd_end(args: argparse.Namespace) -> int:
    u = store.end_unit(
        args.unit_id,
        actual_min=args.minutes,
        interrupts=args.interrupts,
        recall=args.recall,
        story=args.story,
        notes=args.note,
        db=args.db,
    )
    s = u["stats"]
    minutes = "时长未知" if u["actual_min"] is None else f"{u['actual_min']:g} 分钟"
    print(f"单元 #{u['id']} 结束 · {minutes} / 中断 {u['interrupts']} 次"
          f" / 复述 {u['recall'] if u['recall'] is not None else '—'}")
    print(f"做题 {s['attempts']} 道，独立 {s['independent']}（{_pct(s['independent_rate'])}），"
          f"首次正确 {_pct(s['first_try_rate'])}，能讲清 {_pct(s['explain_rate'])}")
    return 0


def _pct(v: Any) -> str:
    return "—" if v is None else f"{v:.0%}"


def cmd_week(args: argparse.Namespace) -> int:
    p = store.get_practice_stats(args.days, subject=args.subject, db=args.db)
    print(f"近 {p['window_days']} 天：{p['units']} 个单元 / {p['minutes']} 分钟"
          f"（平均 {p['avg_unit_min'] or '—'} 分钟）")
    if p.get("open_units"):
        print(f"  另有 {p['open_units']} 个未结束单元，不计入时长和练习比例")
    print(f"  独立完成率 {_pct(p['independent_rate'])}   首次正确率 {_pct(p['first_try_rate'])}"
          f"   复习准时率 {_pct(p['on_time_rate'])}")
    print(f"  连续零中断单元 {p['zero_interrupt_streak']} 个"
          f"   满足升时条件（零中断+复述≥2）{p['focus_streak']} 个（≥6 可升级时长）"
          f"   能讲清比例 {_pct(p['explain_rate'])}")
    print("\n[最近单元]")
    _print_table(store.list_units(args.days, subject=args.subject, limit=args.limit, db=args.db), [
        ("id", "ID"), ("started_at_iso", "开始"), ("subject", "科目"),
        ("target", "靶点"), ("actual_min", "分钟"), ("interrupts", "中断"), ("recall", "复述"),
    ])
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    info = store.backup_db(args.out, keep=args.keep, db=args.db)
    mb = info["bytes"] / 1024 / 1024
    print(f"快照已生成: {info['path']}")
    print(f"  大小 {mb:.2f} MB，{info['mistakes']} 道错题，完整性 {info['integrity']}")
    if info["pruned"]:
        print(f"  已清理旧快照 {len(info['pruned'])} 份: {', '.join(info['pruned'])}")
    if args.json:
        json_path = str(Path(info["path"]).with_suffix(".json"))
        n = store.export_json(json_path, db=args.db)
        print(f"  附带 JSON 导出 {n} 道 -> {json_path}")
    return 0


def _nonempty_db_path(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("数据库路径不能为空")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mistake-bank", description="SQLite 错题库")
    p.add_argument("--db", type=_nonempty_db_path,
                   help="数据库路径（优先于 MISTAKE_DB；默认 data/mistakes.db）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="建库/补表").set_defaults(func=cmd_init)

    a = sub.add_parser("add", help="新增一道错题")
    a.add_argument("question")
    a.add_argument("-a", "--answer", default="")
    a.add_argument("-s", "--subject", default="general")
    a.add_argument("-t", "--topic")
    a.add_argument("--my-answer", dest="my_answer")
    a.add_argument("-e", "--error-reason", dest="error_reason")
    a.add_argument("-n", "--notes")
    a.add_argument("--source")
    a.add_argument("-d", "--difficulty", type=int, default=3)
    a.add_argument("--tags", help="逗号分隔")
    a.set_defaults(func=cmd_add)

    d = sub.add_parser("due", help="查看今天该复习的题")
    d.add_argument("-l", "--limit", type=int, default=20)
    d.add_argument("-s", "--subject")
    d.set_defaults(func=cmd_due)

    r = sub.add_parser("review", help="记录一次复习")
    r.add_argument("mistake_id", type=int)
    r.add_argument("rating", type=int, choices=[0, 1, 2, 3])
    r.add_argument("-n", "--note")
    r.set_defaults(func=cmd_review)

    st = sub.add_parser("stats", help="学情统计")
    st.add_argument("-s", "--subject")
    st.set_defaults(func=cmd_stats)

    se = sub.add_parser("search", help="检索")
    se.add_argument("query", nargs="?", default=None)
    se.add_argument("-s", "--subject")
    se.add_argument("--tags", nargs="*")
    se.add_argument("-l", "--limit", type=int, default=20)
    se.add_argument("--order-by", dest="order_by", default="auto")
    se.set_defaults(func=cmd_search)

    sh = sub.add_parser("show", help="查看单题详情")
    sh.add_argument("mistake_id", type=int)
    sh.set_defaults(func=cmd_show)

    ex = sub.add_parser("export", help="导出为 JSON（可只导某一科）")
    ex.add_argument("path")
    ex.add_argument("-s", "--subject", help="只导出该学科")
    ex.add_argument("--no-archived", dest="no_archived", action="store_true",
                    help="排除已归档的题")
    ex.set_defaults(func=cmd_export)

    su = sub.add_parser("start", help="开始一个学习单元")
    su.add_argument("subject", help="科目，如 maths / c")
    su.add_argument("target", help="靶点：这一单元只解决的那一个点")
    su.add_argument("-m", "--minutes", type=int, default=20)
    su.add_argument("--allow-open", action="store_true", help="用户明确要求另开时使用")
    su.set_defaults(func=cmd_start)

    at = sub.add_parser("attempt", help="记录一道题（对的错的都记）")
    at.add_argument("question")
    at.add_argument("-u", "--unit", type=int)
    at.add_argument("-s", "--subject")
    at.add_argument("-t", "--topic")
    at.add_argument("--wrong", action="store_true", help="答错（默认答对）")
    at.add_argument("--hint", type=int, default=0, choices=[0, 1, 2, 3],
                    help="提示级别 0 无 / 1 指方向 / 2 关键一步 / 3 完整示范")
    at.add_argument("--guessed", action="store_true", help="猜对的（不算独立完成）")
    at.add_argument("--first", dest="first", action="store_true", default=None,
                    help="第一次就答对")
    at.add_argument("--no-first", dest="first", action="store_false")
    at.add_argument("--explain", dest="explain", action="store_true", default=None,
                    help="能说清理由（会讲的判据）")
    at.add_argument("--no-explain", dest="explain", action="store_false")
    at.add_argument("-e", "--error-reason", dest="error_reason")
    at.add_argument("--ms", type=int, help="作答耗时（毫秒）")
    at.set_defaults(func=cmd_attempt)

    en = sub.add_parser("end", help="结束一个单元")
    en.add_argument("unit_id", type=int)
    en.add_argument("-m", "--minutes", type=float, help="实际时长（不传记为未知，不按墙钟估算）")
    en.add_argument("-i", "--interrupts", type=int, help="中断次数")
    en.add_argument("-r", "--recall", type=int, choices=[0, 1, 2, 3], help="事后复述 0..3")
    en.add_argument("--story", help="用过的故事编号")
    en.add_argument("-n", "--note")
    en.set_defaults(func=cmd_end)

    wk = sub.add_parser("week", help="周复盘三指标 + 最近单元")
    wk.add_argument("-d", "--days", type=int, default=7)
    wk.add_argument("-s", "--subject")
    wk.add_argument("-l", "--limit", type=int, default=20)
    wk.set_defaults(func=cmd_week)

    bk = sub.add_parser("backup", help="整库快照到 data/archive/")
    bk.add_argument("-o", "--out", help="目标路径（默认 data/archive/mistakes-<时间戳>.db）")
    bk.add_argument("-k", "--keep", type=int, default=0,
                    help="只保留最新 N 份快照，0 表示全部保留")
    bk.add_argument("--json", action="store_true", help="同时导出一份同名 JSON")
    bk.set_defaults(func=cmd_backup)

    return p


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
