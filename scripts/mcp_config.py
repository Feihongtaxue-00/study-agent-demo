"""打印可直接粘贴的 MCP 配置（路径按当前目录自动生成）。

    python scripts/mcp_config.py

支持 opencode（新版 mcp.servers 结构）和 Claude Desktop。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")


def main() -> int:
    python = str(PY) if PY.exists() else sys.executable
    db = str(ROOT / "data" / "mistakes.db")
    cwd = str(ROOT)

    opencode = {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "servers": {
                "mistake-bank": {
                    "type": "local",
                    "command": [python, "-m", "mistake_bank.mcp_server"],
                    "cwd": cwd,
                    "environment": {"MISTAKE_DB": db},
                    "disabled": False,
                }
            }
        },
    }
    claude = {
        "mcpServers": {
            "mistake-bank": {
                "command": python,
                "args": ["-m", "mistake_bank.mcp_server"],
                "env": {"MISTAKE_DB": db},
            }
        }
    }

    print("== opencode（写入 opencode.jsonc）==")
    print("注意新版是 mcp.servers 这层；老版本没有 servers，二选一，不要混用。")
    print(json.dumps(opencode, ensure_ascii=False, indent=2))
    print()
    print("== Claude Desktop（写入 claude_desktop_config.json）==")
    print(json.dumps(claude, ensure_ascii=False, indent=2))
    print()
    print(f"Python : {python}")
    print(f"cwd    : {cwd}")
    print(f"DB     : {db}")
    print()
    print("如果 .venv 不存在，先运行 setup；或把 command 换成系统 python。")
    print("改完配置后重启客户端，确认工具列表里出现 add_mistake / get_stats 等。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
