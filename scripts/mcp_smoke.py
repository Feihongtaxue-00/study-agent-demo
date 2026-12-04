"""端到端冒烟测试：真的把 MCP server 当子进程拉起来，用 JSON-RPC 走一遍。

不依赖任何 MCP 客户端 SDK —— 直接按规范往 stdin 写行、从 stdout 读行，
所以它同时验证了"内置 raw 后端"和"官方 SDK 后端"（两者协议行为一致）。

    python scripts/mcp_smoke.py                 # 自动选后端
    python scripts/mcp_smoke.py --backend raw   # 强制内置实现
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mistake_bank.stdio import configure_utf8_stdio  # noqa: E402


class McpClient:
    def __init__(self, cmd: list[str], env: dict[str, str] | None = None) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        self._id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)
        return self._read()

    def notify(self, method: str, params: dict | None = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)

    def _write(self, msg: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read(self) -> dict:
        assert self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                err = (self.proc.stderr.read() if self.proc.stderr else "")
                raise RuntimeError(f"server 提前退出。stderr:\n{err}")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                # 有些实现会往 stdout 打日志，跳过
                print(f"[skip non-json stdout] {line[:120]}", file=sys.stderr)
                continue
            if "id" in msg:
                return msg

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def payload_text(resp: dict) -> str:
    return "\n".join(c.get("text", "") for c in resp.get("result", {}).get("content", []))


def main() -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["auto", "raw", "sdk", "fastmcp"], default="auto")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="mcp-smoke-"))
    db = tmp / "smoke.db"

    cmd = [sys.executable, "-m", "mistake_bank.mcp_server", "--db", str(db), "--log-level", "ERROR"]
    if args.backend != "auto":
        cmd += ["--backend", args.backend]
    # 子进程的 stdout 必须是 UTF-8，否则 Windows 默认 cp936 会把中文协议内容弄坏
    env = os.environ | {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    print("启动:", " ".join(cmd))

    c = McpClient(cmd, env=env)
    try:
        init = c.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "smoke", "version": "0"},
        })
        assert "result" in init, init
        info = init["result"]["serverInfo"]
        print(f"✓ initialize -> {info['name']} v{info['version']} "
              f"(protocol {init['result']['protocolVersion']})")
        c.notify("notifications/initialized")

        tools = c.request("tools/list")["result"]["tools"]
        print(f"✓ tools/list -> {len(tools)} 个工具")
        for t in tools:
            req = t["inputSchema"].get("required", [])
            print(f"   - {t['name']:<18} required={req}")

        add = c.request("tools/call", {
            "name": "add_mistake",
            "arguments": {
                "question": "求 y=sin(2x) 的导数",
                "answer": "2cos(2x)",
                "subject": "maths",
                "topic": "导数",
                "my_answer": "cos(2x)",
                "error_reason": "粗心",
                "tags": ["求导", "复合函数"],
                "difficulty": 4,
            },
        })
        assert not add["result"].get("isError"), add
        rec = json.loads(payload_text(add))
        print(f"✓ tools/call add_mistake -> id={rec['id']} tags={rec['tags']} "
              f"错因={rec['error_reason_label']}")
        assert rec["error_reason"] == "careless"  # 中文错因被规范化

        due = json.loads(payload_text(c.request("tools/call", {
            "name": "list_due", "arguments": {"limit": 5},
        })))
        print(f"✓ tools/call list_due -> 到期 {due['total_due']} 道")
        assert due["total_due"] == 1

        rev = json.loads(payload_text(c.request("tools/call", {
            "name": "record_review",
            "arguments": {"mistake_id": rec["id"], "rating": 2},
        })))
        print(f"✓ tools/call record_review -> 状态 {rev['state']}，"
              f"间隔 {rev['interval_days']} 天，下次 {rev['due_at_iso']}")
        assert rev["interval_days"] == 1.0

        stats = json.loads(payload_text(c.request("tools/call", {
            "name": "get_stats", "arguments": {},
        })))
        print(f"✓ tools/call get_stats -> 总 {stats['total']} 道，"
              f"到期 {stats['due_now']}，学科 {[s['subject'] for s in stats['by_subject']]}")

        an = json.loads(payload_text(c.request("tools/call", {
            "name": "get_analysis", "arguments": {"days": 30, "top": 3},
        })))
        assert "headline" in an and "actions" in an and "weak_points" in an, an
        print(f"✓ tools/call get_analysis -> {an['totals']['mistakes']} 道 / "
              f"行动项 {len(an['actions'])} 条")
        print(f"   {an['headline']}")

        err = c.request("tools/call", {"name": "get_mistake", "arguments": {"mistake_id": 9999}})
        assert err["result"].get("isError") is True
        print(f"✓ 错误路径 -> isError=True ({payload_text(err)})")

        bad = c.request("tools/call", {"name": "no_such_tool", "arguments": {}})
        # 规范允许两种表达：JSON-RPC error 或工具级 isError，两个后端各自不同都算通过
        if "error" in bad:
            print(f"✓ 未知工具 -> JSON-RPC error {bad['error']['code']}: "
                  f"{bad['error']['message'][:60]}")
        else:
            assert bad["result"].get("isError") is True, bad
            print(f"✓ 未知工具 -> isError=True ({payload_text(bad)[:80]})")

        print("\n全部通过 ✅")
        return 0
    finally:
        c.close()


if __name__ == "__main__":
    raise SystemExit(main())
