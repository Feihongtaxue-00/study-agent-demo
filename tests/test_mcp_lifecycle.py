"""MCP 课程生命周期：start_unit / checkpoint / end_unit 必须和 lesson 同一条存档链路。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mistake_bank import lesson, mcp_server, store


class McpLifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="study-mcp-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "data" / "study.db"
        store.init_db(self.db)
        (self.root / "week.md").write_text(
            "# 本周\n- [ ] H1 · 数学\n", encoding="utf-8"
        )
        self.env = patch.dict(os.environ, {"MISTAKE_DB": str(self.db)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.project = patch.object(store, "PROJECT_DIR", self.root)
        self.project.start()
        self.addCleanup(self.project.stop)

    def test_start_checkpoint_end_share_lesson_archive(self):
        unit = mcp_server.start_unit("maths", "MCP 靶点")
        self.assertEqual(unit["subject"], "maths")
        with self.assertRaisesRegex(ValueError, "已有未结束单元"):
            mcp_server.start_unit("c", "另一个单元")

        mistake = store.add_mistake("复习题", subject="maths", db=self.db)
        reviewed = mcp_server.record_review(
            mistake["id"], 2, unit_id=unit["id"], correct=True, first_try=True
        )
        self.assertEqual(reviewed["attempt"]["mistake_id"], mistake["id"])
        self.assertEqual(reviewed["review"]["review_count"], 1)

        checkpoint = mcp_server.lesson_checkpoint(
            unit["id"], progress="学到一个点", next_step="下一问"
        )
        self.assertEqual(checkpoint["progress"], "学到一个点")

        result = mcp_server.end_unit(
            unit["id"], actual_min=20, interrupts=0, recall=2, notes="MCP 收尾"
        )
        self.assertFalse(result["sync"]["errors"])
        log = Path(result["sync"]["log"])
        self.assertTrue(log.is_file())
        self.assertIn(f"<!-- lesson-unit:{unit['id']} -->", log.read_text(encoding="utf-8"))
        self.assertEqual(lesson.status(db=self.db, root=self.root)["pending_sync"], [])
        self.assertFalse(lesson.status(db=self.db, root=self.root)["open_units"])
        self.assertFalse(mcp_server.lesson_sync(unit["id"])["errors"])

    def test_lesson_status_tool_reads_open_unit(self):
        unit = mcp_server.start_unit("maths", "待续单元")
        state = mcp_server.lesson_status()
        self.assertEqual(state["open_units"][0]["id"], unit["id"])
        self.assertEqual(state["open_units"][0]["checkpoint"]["status"], "active")


if __name__ == "__main__":
    unittest.main()
