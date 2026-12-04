"""Windows 默认 GBK 下的 UTF-8 回归测试。

这些测试故意清掉 PYTHONIOENCODING / PYTHONUTF8，模拟 Agent 从管道启动
Python 的真实环境；如果入口没有重配标准流，就会在 ⚠ / ↔ 处直接失败。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mistake_bank import store

ROOT = Path(__file__).resolve().parents[1]


class Utf8StdioCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="study-utf8-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "study.db"
        store.init_db(self.db)
        self.mistake = store.add_mistake(
            "中文⚠题干", subject="c", topic="没听过的主题",
            notes="⚠ 原卷有警告", db=self.db,
        )

    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.pop("PYTHONIOENCODING", None)
        env.pop("PYTHONUTF8", None)
        env["PYTHONPATH"] = str(ROOT)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def run_python(self, *args: str, input: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, *args],
            cwd=ROOT,
            env=self.env(),
            input=input.encode("utf-8") if input is not None else None,
            capture_output=True,
            timeout=60,
        )

    def test_lesson_status_uses_utf8_when_piped(self):
        result = self.run_python(
            "-m", "mistake_bank.lesson", "--db", str(self.db), "status"
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        stdout = result.stdout.decode("utf-8")
        self.assertIn("⚠", stdout)
        self.assertEqual(json.loads(stdout)["database"], str(self.db.resolve()))

    def test_cli_show_uses_utf8_when_piped(self):
        result = self.run_python(
            "-m", "mistake_bank.cli", "--db", str(self.db), "show", str(self.mistake["id"])
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        payload = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual(payload["notes"], "⚠ 原卷有警告")

    def test_analyze_uses_utf8_and_explicit_db(self):
        out = self.root / "analysis"
        result = self.run_python(
            str(ROOT / "scripts" / "analyze.py"),
            "--db", str(self.db), "--out", str(out), "--days", "7", "--no-json",
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertIn("⚠", result.stdout.decode("utf-8"))
        self.assertTrue((out / "report-2026-12-04.md").exists()
                        or list(out.glob("report-*.md")))

    def test_raw_mcp_stdio_is_utf8(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "utf8-test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "add_mistake",
                        "arguments": {"question": "中文⚠题", "notes": "⚠"}}},
        ]
        payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
        result = self.run_python(
            "-m", "mistake_bank.mcp_server", "--db", str(self.db),
            "--backend", "raw", "--log-level", "ERROR", input=payload,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        responses = {
            msg["id"]: msg for msg in (
                json.loads(line) for line in result.stdout.decode("utf-8").splitlines()
                if line.strip()
            )
        }
        tools = responses[2]["result"]["tools"]
        self.assertGreaterEqual(len(tools), 23)
        self.assertIn("↔", json.dumps(tools, ensure_ascii=False))
        text = responses[3]["result"]["content"][0]["text"]
        self.assertFalse(responses[3]["result"]["isError"])
        self.assertEqual(json.loads(text)["question"], "中文⚠题")


if __name__ == "__main__":
    unittest.main()
