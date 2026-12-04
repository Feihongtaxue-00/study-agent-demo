"""错题分析 CLI —— 逻辑在 `mistake_bank/analysis.py`，本文件只是入口。

    python scripts/analyze.py
    python scripts/analyze.py --days 7 --no-json
    python scripts/analyze.py --db data/restored-working.db
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mistake_bank import analysis, store  # noqa: E402
from mistake_bank.stdio import configure_utf8_stdio  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser(description="错题分析报告生成器")
    ap.add_argument("--db", default=None, help="数据库路径（默认 MISTAKE_DB / data/mistakes.db）")
    ap.add_argument("--out", default=None, help="输出目录（默认 <项目>/analysis）")
    ap.add_argument("--days", type=int, default=30, help="近 N 天窗口")
    ap.add_argument("--no-json", action="store_true", help="不写同名 JSON")
    ap.add_argument("--backup", action="store_true",
                    help="跑报告前先做一次整库快照（周复盘固定动作）")
    args = ap.parse_args(argv)

    if args.backup:
        info = store.backup_db(db=args.db)
        print(f"快照: {info['path']}（{info['mistakes']} 道，完整性 {info['integrity']}）")

    res = analysis.build_report(args.days, args.out, write_json=not args.no_json,
                                db=args.db)
    data, act = res["data"], res["actions"]

    print(f"报告: {res['md_path']}")
    print(f"考点表: 解析到 {data['points_parsed']} 个考点，匹配上 {len(data['points'])} 个")
    if data["points_parsed"] == 0:
        print("⚠ 一个考点都没解析到 —— 检查 考点.md 的表格格式和 <!-- subject: xx --> 注释")
    if data["unmatched"]:
        print(f"⚠ {len(data['unmatched'])} 道错题的 topic 匹配不到考点，见报告「归属不明的 topic」")
    pr = data.get("practice") or {}
    if pr.get("units") or pr.get("attempts"):
        def _pct(v: float | None) -> str:
            return "—" if v is None else f"{v:.0%}"
        print(f"练习: {pr['units']} 个单元 / {pr['attempts']} 道题 · "
              f"独立 {_pct(pr['independent_rate'])} · 首次正确 {_pct(pr['first_try_rate'])} · "
              f"准时 {_pct(pr['on_time_rate'])}")

    print(f"结论: {analysis.headline(data)}")
    print(f"行动项: {len(act)} 条")
    for a in act[:3]:
        text = a["text"]
        print(f"  [{a['level']}] {text[:60]}…" if len(text) > 60 else f"  [{a['level']}] {text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
