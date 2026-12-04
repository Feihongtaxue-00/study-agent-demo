"""跑一遍 demo 的典型动线。

所有写操作都在**临时副本**上完成，不会改 data/mistakes.db。
用法：python scripts/demo_tour.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mistake_bank import lesson, store  # noqa: E402
from mistake_bank.stdio import configure_utf8_stdio  # noqa: E402

SOURCE_DB = ROOT / "data" / "mistakes.db"


def run(*args: str) -> int:
    cmd = [sys.executable, *args]
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        cmd, cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env,
    )
    if proc.stdout.strip():
        print(proc.stdout.rstrip())
    if proc.returncode != 0 and proc.stderr.strip():
        print(proc.stderr.rstrip(), file=sys.stderr)
    return proc.returncode


def section(title: str) -> None:
    print()
    print("=" * 62)
    print(title)
    print("=" * 62)


def main() -> int:
    configure_utf8_stdio()
    if not SOURCE_DB.is_file():
        print("还没有 demo 数据。先运行：python scripts/demo_seed.py")
        return 1

    with tempfile.TemporaryDirectory(prefix="study-agent-tour-") as tmp:
        tmp = Path(tmp)
        work_db = tmp / "tour.db"
        info = store.backup_db(work_db, db=SOURCE_DB)
        print(f"演示库：临时副本 {work_db}（{info['mistakes']} 道题，完整性 {info['integrity']}）")

        section("1. 课程入口：看未结束单元、最近完成、到期题")
        st = lesson.status(db=work_db)
        for u in st["open_units"]:
            print(f"未结束单元 #{u['id']} [{u['subject']}] {u['target']}")
            if u["checkpoint"]:
                cp = u["checkpoint"]
                print(f"  上次进度：{cp.get('progress') or '未记录'}")
                print(f"  卡点：{cp.get('blocker') or '未记录'}")
                print(f"  下一问：{cp.get('next_step') or '未记录'}")
        last = st["last_finished_unit"]
        if last:
            print(f"最近完成：#{last['id']} [{last['subject']}] {last['target']}")
        print(f"到期题：{st['due']['total_due']} 道")

        section("2. 学情快照：总量 / 到期 / 学科 / 错因 / 薄弱点")
        run("-m", "mistake_bank.cli", "--db", str(work_db), "stats")

        section("3. 到期队列：按最急优先")
        run("-m", "mistake_bank.cli", "--db", str(work_db), "due")

        section("4. 复习一道：评分 2（正常），自动算下次到期")
        run("-m", "mistake_bank.cli", "--db", str(work_db), "review", "1", "2")

        section("5. 周复盘：独立完成率 / 首次正确率 / 复习准时率")
        run("-m", "mistake_bank.cli", "--db", str(work_db), "week")

        section("6. 错题分析报告：确定性统计 + 候选行动项")
        report_dir = tmp / "report"
        run("scripts/analyze.py", "--db", str(work_db), "--out", str(report_dir), "--no-json")
        md = report_dir / f"report-{__import__('datetime').date.today():%Y-%m-%d}.md"
        if md.is_file():
            print(f"\n完整报告（临时）：{md}")
            print("----- 报告开头 -----")
            print("\n".join(md.read_text(encoding="utf-8").splitlines()[:18]))

        section("7. MCP 工具面")
        from mistake_bank import mcp_server
        print(f"已注册 {len(mcp_server.REGISTRY)} 个 MCP 工具：")
        for name in sorted(mcp_server.REGISTRY):
            print(f"  - {name}")

    print()
    print("演示结束：以上写操作都在临时副本上，data/mistakes.db 未被修改。")
    print("下一步：在支持 MCP 的 AI 客户端里打开本目录，说「开始上课」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
