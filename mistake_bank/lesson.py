"""上课闭环：恢复进度、保存课堂检查点、收尾和备份。

数据库保存单元与可续课的信息；日志和周计划是人可读的副本。
每一步都可以重试，收尾后可用 sync 补写日志、重新备份。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from contextlib import closing
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from . import store
from .stdio import configure_utf8_stdio


_CHECKPOINT_SQL = """\
CREATE TABLE IF NOT EXISTS lesson_checkpoint (
    unit_id INTEGER PRIMARY KEY REFERENCES unit(id) ON DELETE CASCADE,
    progress TEXT,
    blocker TEXT,
    next_step TEXT,
    network TEXT,
    homework TEXT,
    plan_item TEXT,
    last_answer TEXT,
    last_feedback TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    synced_at INTEGER,
    sync_error TEXT,
    updated_at INTEGER NOT NULL
)
"""
_FIELDS = ("progress", "blocker", "next_step", "network", "homework", "plan_item",
           "last_answer", "last_feedback")
_UNKNOWN_INTERRUPTS = store.UNKNOWN_INTERRUPTS
_SUBJECT_DIRS = {
    "maths": Path("maths"),
    "c": Path("programming language") / "c",
}
_SUBJECT_TITLES = {"maths": "高数", "c": "C 语言"}


def _subject_dir(subject: str) -> Path:
    """已知科目用固定目录，未知科目用安全 slug，避免单元永远无法同步。"""
    if subject in _SUBJECT_DIRS:
        return _SUBJECT_DIRS[subject]
    safe = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "-", str(subject)).strip("-")
    return Path("subjects") / (safe or "general")


def _subject_title(subject: str) -> str:
    return _SUBJECT_TITLES.get(subject, str(subject))


def _db_path(db: str | Path | None = None) -> Path:
    """禁止课程入口因路径错误而悄悄创建空库。"""
    path = Path(db).expanduser().resolve() if db is not None else store.db_path().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到学习数据库：{path}。请检查 MISTAKE_DB 或先明确初始化。")
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"unit", "attempt", "mistake", "review_log", "meta"} <= tables:
            raise ValueError(f"数据库不是完整的学习库：{path}")
        identity = conn.execute("SELECT value FROM meta WHERE key='created_at'").fetchone()
    if identity is None or not identity[0]:
        raise ValueError(f"学习库缺少身份标记：{path}")
    marker = store.PROJECT_DIR / "data" / "lesson-bank.json"
    if db is None and marker.is_file():
        expected = json.loads(marker.read_text(encoding="utf-8"))
        if expected.get("created_at") != identity[0]:
            raise ValueError(f"当前库身份与已登记学习库不符：{path}；请检查 MISTAKE_DB，切勿覆盖记录")
    return path


def _checkpoint(conn: sqlite3.Connection, unit_id: int) -> dict[str, Any] | None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lesson_checkpoint'"
    ).fetchone():
        return None
    row = conn.execute("SELECT * FROM lesson_checkpoint WHERE unit_id = ?", (unit_id,)).fetchone()
    return dict(row) if row is not None else None


def get_checkpoint(unit_id: int, *, db: str | Path | None = None) -> dict[str, Any] | None:
    """读取一个单元的课堂检查点；MCP 收尾时用它补 progress/next_step。"""
    path = _db_path(db)
    with store.session(path) as conn:
        return _checkpoint(conn, int(unit_id))


def status(*, subject: str | None = None, db: str | Path | None = None,
           root: str | Path | None = None) -> dict[str, Any]:
    """查看全部未结束单元、最近完成的单元、到期题和周计划，不创建新库。"""
    path = _db_path(db)
    base = Path(root) if root is not None else store.PROJECT_DIR
    with store.session(path) as conn:
        where = " WHERE subject = ?" if subject else ""
        params = [subject] if subject else []
        open_rows = conn.execute(
            "SELECT * FROM unit" + where + (" AND" if where else " WHERE")
            + " ended_at IS NULL ORDER BY started_at DESC, id DESC", params,
        ).fetchall()
        recent = conn.execute(
            "SELECT * FROM unit" + where + (" AND" if where else " WHERE")
            + " ended_at IS NOT NULL ORDER BY ended_at DESC, id DESC LIMIT 1", params,
        ).fetchone()

        def detail(row: sqlite3.Row) -> dict[str, Any]:
            result = dict(row)
            result["started_at_iso"] = store.iso(result["started_at"])
            result["ended_at_iso"] = store.iso(result["ended_at"])
            result["checkpoint"] = _checkpoint(conn, result["id"])
            result["attempts"] = [dict(a) for a in conn.execute(
                "SELECT * FROM attempt WHERE unit_id = ? ORDER BY id", (result["id"],)
            )]
            return result

        open_units = [detail(row) for row in open_rows]
        last_unit = detail(recent) if recent is not None else None
        pending_sync: list[dict[str, Any]] = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lesson_checkpoint'").fetchone():
            pending_sync = [dict(row) for row in conn.execute(
                """SELECT c.unit_id, c.status, c.sync_error FROM lesson_checkpoint c
                   JOIN unit u ON u.id = c.unit_id
                   WHERE u.ended_at IS NOT NULL AND c.synced_at IS NULL
                   ORDER BY u.ended_at DESC, u.id DESC"""
            )]
        recent_stories = [dict(row) for row in conn.execute(
            """SELECT id, story, target, started_at, ended_at FROM unit
                WHERE story IS NOT NULL AND TRIM(story) <> ''
                ORDER BY COALESCE(ended_at, started_at) DESC, id DESC LIMIT 5"""
        )]
    week = base / "week.md"
    return {
        "database": str(path),
        "open_units": open_units,
        "last_finished_unit": last_unit,
        "pending_sync": pending_sync,
        "recent_stories": recent_stories,
        "due": store.list_due(2, subject=subject, db=path),
        "week_path": str(week),
        "week_plan": week.read_text(encoding="utf-8") if week.is_file() else None,
    }


def start(subject: str, target: str, *, planned_min: int = 20,
          allow_open: bool = False, db: str | Path | None = None) -> dict[str, Any]:
    """有未结束单元时默认不另开，只有用户明确要求时才允许。"""
    path = _db_path(db)
    t = (target or "").strip()
    subj = (subject or "").strip()
    if not t or not subj:
        raise ValueError("subject 和 target 不能为空")
    if not 5 <= int(planned_min) <= 180:
        raise ValueError("planned_min 应在 5..180 之间")
    ts = store.now()
    with store.session(path) as conn, store.transaction(conn):
        existing = conn.execute(
            "SELECT id, subject, target FROM unit WHERE ended_at IS NULL ORDER BY id"
        ).fetchall()
        if existing and not allow_open:
            ids = ", ".join(f"#{r['id']} {r['subject']} {r['target']}" for r in existing)
            raise ValueError(f"已有未结束单元：{ids}；先恢复，或按用户选择处理。")
        cur = conn.execute(
            "INSERT INTO unit(subject, target, planned_min, started_at, created_at) VALUES (?,?,?,?,?)",
            (subj, t, int(planned_min), ts, ts),
        )
        uid = int(cur.lastrowid)
        conn.execute(_CHECKPOINT_SQL)
        conn.execute("INSERT INTO lesson_checkpoint(unit_id, updated_at) VALUES (?,?)", (uid, ts))
    return store.get_unit(uid, db=path)  # type: ignore[return-value]


def checkpoint(unit_id: int, *, progress: str | None = None, blocker: str | None = None,
               next_step: str | None = None, network: str | None = None,
               homework: str | None = None, plan_item: str | None = None,
               last_answer: str | None = None, last_feedback: str | None = None,
               db: str | Path | None = None) -> dict[str, Any]:
    """课堂中及时保存有证据的结果及下次第一步；未传字段保持原样。"""
    path = _db_path(db)
    values = {"progress": progress, "blocker": blocker, "next_step": next_step,
              "network": network, "homework": homework, "plan_item": plan_item,
              "last_answer": last_answer, "last_feedback": last_feedback}
    if all(value is None for value in values.values()):
        raise ValueError("至少提供一项要保存的进度")
    with store.session(path) as conn, store.transaction(conn):
        row = conn.execute("SELECT ended_at FROM unit WHERE id = ?", (unit_id,)).fetchone()
        if row is None:
            raise LookupError(f"单元 {unit_id} 不存在")
        if row["ended_at"] is not None:
            raise ValueError(f"单元 {unit_id} 已结束，不能再改课堂检查点")
        conn.execute(_CHECKPOINT_SQL)
        conn.execute("INSERT OR IGNORE INTO lesson_checkpoint(unit_id, updated_at) VALUES (?,?)",
                     (unit_id, store.now()))
        fields = [f"{key} = ?" for key in _FIELDS if values[key] is not None]
        params: list[Any] = [values[key].strip() for key in _FIELDS if values[key] is not None]
        conn.execute(f"UPDATE lesson_checkpoint SET {', '.join(fields)}, updated_at = ? WHERE unit_id = ?",
                     params + [store.now(), unit_id])
        saved = _checkpoint(conn, unit_id)
    assert saved is not None
    return saved


def attempt(unit_id: int, question: str, *, correct: bool, topic: str | None = None,
            hint_level: int = 0, guessed: bool = False, first_try: bool | None = None,
            can_explain: bool | None = None, mistake_id: int | None = None,
            error_reason: str | None = None, db: str | Path | None = None) -> dict[str, Any]:
    """记录课堂作答；答错或猜对时由调用者确认后入错题库。"""
    path = _db_path(db)
    unit = store.get_unit(unit_id, include_attempts=False, db=path)
    if unit is None:
        raise LookupError(f"单元 {unit_id} 不存在")
    if not unit["open"]:
        raise ValueError(f"单元 {unit_id} 已结束")
    return store.log_attempt(question, unit_id=unit_id, topic=topic, correct=correct,
                             hint_level=hint_level, guessed=guessed, first_try=first_try,
                             can_explain=can_explain, mistake_id=mistake_id,
                             error_reason=error_reason, db=path)


def review(unit_id: int, mistake_id: int, rating: int, *, correct: bool,
           hint_level: int = 0, guessed: bool = False, first_try: bool | None = None,
           can_explain: bool | None = None, note: str | None = None,
           duration_ms: int | None = None,
           db: str | Path | None = None) -> dict[str, Any]:
    """一次事务记复习调度和作答，避免漏记或重复统计。"""
    path = _db_path(db)
    unit = store.get_unit(unit_id, include_attempts=False, db=path)
    if unit is None:
        raise LookupError(f"单元 {unit_id} 不存在")
    if not unit["open"]:
        raise ValueError(f"单元 {unit_id} 已结束")
    return store.review_attempt(mistake_id, rating, unit_id=unit_id, correct=correct,
                                hint_level=hint_level, guessed=guessed, first_try=first_try,
                                can_explain=can_explain, note=note,
                                duration_ms=duration_ms, db=path)


def _one_line(value: Any, default: str = "未记录") -> str:
    if value is None or not str(value).strip():
        return default
    return " / ".join(str(value).strip().splitlines())


def _write_log(unit: dict[str, Any], checkpoint_data: dict[str, Any], base: Path) -> str | None:
    date = datetime.fromtimestamp(unit["started_at"])
    path = base / _subject_dir(unit["subject"]) / "log" / f"{date:%Y-%m}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = f"<!-- lesson-unit:{unit['id']} -->"
    if not path.exists():
        path.write_text(
            f"# {_subject_title(unit['subject'])} · 单元日志 · {date:%Y-%m}\n",
            encoding="utf-8",
        )
    text = path.read_text(encoding="utf-8")
    if marker in text:
        return str(path)
    minutes = f"{unit['actual_min']:g} 分钟" if unit["actual_min"] is not None else "时长未知"
    interrupts = "未知" if _UNKNOWN_INTERRUPTS in (unit["notes"] or "") else str(unit["interrupts"])
    recall = str(unit["recall"]) if unit["recall"] is not None else "未知"
    title = _subject_title(unit["subject"])
    state = "完成" if checkpoint_data["status"] == "completed" else "未完成"
    stats = unit["stats"]
    story_suffix = f" · 故事#{unit['story']}" if unit.get("story") else ""
    log = (
        f"\n{marker}\n## {date:%m-%d %H:%M} · {title} · {_one_line(unit['target'])} · "
        f"{minutes} / 中断 {interrupts} / 复述 {recall} · 单元#{unit['id']}{story_suffix}\n"
        f"靶点：{_one_line(unit['target'])}（{state}）\n"
        f"结果：{_one_line(checkpoint_data.get('progress'))}；记录作答 {stats['attempts']} 道，独立 {stats['independent']} 道\n"
        f"卡点：{_one_line(checkpoint_data.get('blocker'))}\n"
        f"网络：{_one_line(checkpoint_data.get('network'))}\n"
        f"下次开场问：{_one_line(checkpoint_data.get('next_step'))}\n"
        f"错题与后续：作答流水见单元#{unit['id']}；{_one_line(checkpoint_data.get('homework'))}\n"
    )

    # 现有日志约定“追加在最上面”：插到说明区之后、第一条旧记录之前。
    insert_at: int | None = None
    marker_line = "<!-- 第一条记录从第一个单元开始 -->"
    marker_pos = text.find(marker_line)
    if marker_pos != -1:
        insert_at = marker_pos + len(marker_line)
        if text[insert_at:insert_at + 1] == "\n":
            insert_at += 1
    else:
        first_entry = text.find("\n## ")
        if first_entry != -1:
            insert_at = first_entry + 1
    if insert_at is None:
        insert_at = len(text)

    prefix, suffix = text[:insert_at], text[insert_at:]
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if suffix and not suffix.startswith("\n"):
        suffix = "\n" + suffix
    path.write_text(prefix + log + suffix, encoding="utf-8")
    return str(path)


def _mark_plan(base: Path, plan_item: str | None) -> bool:
    """只勾选准确指定的现有条目，不更改其它周计划。"""
    if not plan_item:
        return False

    if not re.fullmatch(r"[A-Z]+\d+", plan_item):
        raise ValueError(f"周计划编号无效：{plan_item}")
    path = base / "week.md"
    text = path.read_text(encoding="utf-8")
    pattern = rf"(?m)^(- \[)([ xX])(\] {re.escape(plan_item)}\s*·)"
    matches = list(re.finditer(pattern, text))
    if len(matches) != 1:
        raise ValueError(f"周计划中找不到唯一条目 {plan_item}，请人工核对")
    if matches[0].group(2).lower() == "x":
        return True
    text = re.sub(pattern, lambda match: match.group(1) + "x" + match.group(3), text, count=1)
    path.write_text(text, encoding="utf-8")
    return True


def _record_sync(path: Path, unit_id: int, errors: list[str]) -> None:
    with store.session(path) as conn, store.transaction(conn):
        conn.execute("UPDATE lesson_checkpoint SET synced_at = ?, sync_error = ? WHERE unit_id = ?",
                     (None if errors else store.now(), "; ".join(errors) if errors else None, unit_id))


def sync(unit_id: int, *, db: str | Path | None = None,
         root: str | Path | None = None) -> dict[str, Any]:
    """为已结束单元补齐可重试的日志、周计划和完整数据库快照。"""
    path = _db_path(db)
    base = Path(root) if root is not None else store.PROJECT_DIR
    unit = store.get_unit(unit_id, db=path)
    if unit is None:
        raise LookupError(f"单元 {unit_id} 不存在")
    if unit["open"]:
        raise ValueError(f"单元 {unit_id} 还未结束")
    with store.session(path) as conn:
        data = _checkpoint(conn, unit_id)
    if data is None or data["status"] not in ("completed", "partial"):
        raise ValueError("该单元没有可同步的课程收尾记录")
    result: dict[str, Any] = {"unit_id": unit_id, "log": None, "plan_marked": False,
                              "backup": None, "errors": []}
    try:
        result["log"] = _write_log(unit, data, base)
        if result["log"] is None:
            result["errors"].append(f"学科 {unit['subject']} 没有配置日志目录")
    except Exception as exc:
        result["errors"].append(f"学习日志写入失败：{exc}")
    if data["status"] == "completed" and data.get("plan_item"):
        try:
            result["plan_marked"] = _mark_plan(base, data["plan_item"])
        except Exception as exc:
            result["errors"].append(f"周计划更新失败：{exc}")
    _record_sync(path, unit_id, result["errors"])
    try:
        backup = store.backup_db(db=path)
        if backup["integrity"] != "ok":
            raise RuntimeError(f"快照完整性检查失败：{backup['integrity']}")
        result["backup"] = backup
    except Exception as exc:
        result["errors"].append(f"数据库备份失败：{exc}")
        _record_sync(path, unit_id, result["errors"])
    return result


def _apply_checkpoint(conn: sqlite3.Connection, unit_id: int,
                      values: dict[str, Any], status: str, ts: int) -> None:
    fields = [f"{key} = ?" for key, value in values.items() if value is not None]
    params: list[Any] = [value.strip() for value in values.values() if value is not None]
    if not fields:
        return
    conn.execute(
        f"UPDATE lesson_checkpoint SET {', '.join(fields)}, status = ?, updated_at = ? "
        "WHERE unit_id = ?",
        params + [status, ts, unit_id],
    )


def finish(unit_id: int, *, progress: str, next_step: str,
           blocker: str | None = None, network: str | None = None,
           homework: str | None = None, plan_item: str | None = None,
           completed: bool = False, actual_min: float | None = None,
           interrupts: int | None = None, recall: int | None = None,
           story: str | None = None, notes: str | None = None,
           db: str | Path | None = None, root: str | Path | None = None) -> dict[str, Any]:
    """保存收尾信息并结束单元，再备份和同步人类可读的日志。

    对已经由旧版 ``store.end_unit`` / MCP 结束、但没有检查点的单元，
    这里会补建检查点并补写日志；不会覆盖已有的收尾记录。
    """
    path = _db_path(db)
    if not (progress or "").strip() or not (next_step or "").strip():
        raise ValueError("progress 和 next_step 必填；不确定的事实请写明未知")
    minutes = None if actual_min is None else float(actual_min)
    if minutes is not None and not 0 <= minutes <= 1440:
        raise ValueError("actual_min 应在 0..1440 之间")
    if interrupts is not None and interrupts < 0:
        raise ValueError("interrupts 不能为负")
    if recall is not None and recall not in (0, 1, 2, 3):
        raise ValueError("recall 只能是 0..3")
    ts = store.now()
    values = {"progress": progress, "blocker": blocker, "next_step": next_step,
              "network": network, "homework": homework, "plan_item": plan_item}
    status = "completed" if completed else "partial"

    def apply_ended_unit_fields() -> None:
        """收尾旧单元时只补明确传入的字段，不重写 ended_at。"""
        sets: list[str] = []
        params: list[Any] = []
        if minutes is not None:
            sets.append("actual_min = ?")
            params.append(minutes)
        if interrupts is not None:
            sets.append("interrupts = ?")
            params.append(int(interrupts))
        if recall is not None:
            sets.append("recall = ?")
            params.append(int(recall))
        if story is not None:
            sets.append("story = ?")
            params.append(str(story))
        if notes is not None:
            notes_value = notes
            if interrupts is None and _UNKNOWN_INTERRUPTS not in notes_value:
                notes_value = (notes_value + " " + _UNKNOWN_INTERRUPTS).strip()
            sets.append("notes = ?")
            params.append(notes_value)
        if sets:
            params.append(int(unit_id))
            conn.execute(f"UPDATE unit SET {', '.join(sets)} WHERE id = ?", params)

    with store.session(path) as conn, store.transaction(conn):
        row = conn.execute("SELECT * FROM unit WHERE id = ?", (unit_id,)).fetchone()
        if row is None:
            raise LookupError(f"单元 {unit_id} 不存在")
        conn.execute(_CHECKPOINT_SQL)
        existing = _checkpoint(conn, unit_id)
        if row["ended_at"] is not None:
            already_closed = True
            if existing is None:
                conn.execute("INSERT OR IGNORE INTO lesson_checkpoint(unit_id, updated_at) VALUES (?,?)",
                             (unit_id, ts))
                _apply_checkpoint(conn, unit_id, values, status, ts)
                apply_ended_unit_fields()
            elif existing["status"] not in ("completed", "partial"):
                _apply_checkpoint(conn, unit_id, values, status, ts)
                apply_ended_unit_fields()
            # 已有 completed/partial 记录时保持原收尾，不覆盖。
        else:
            already_closed = False
            conn.execute("INSERT OR IGNORE INTO lesson_checkpoint(unit_id, updated_at) VALUES (?,?)",
                         (unit_id, ts))
            _apply_checkpoint(conn, unit_id, values, status, ts)
            sets = ["actual_min = ?", "interrupts = ?", "recall = ?", "ended_at = ?"]
            params: list[Any] = [
                minutes,
                interrupts if interrupts is not None else row["interrupts"],
                recall,
                ts,
            ]
            notes_value = row["notes"] or ""
            if notes is not None:
                notes_value = notes
            if interrupts is None and _UNKNOWN_INTERRUPTS not in notes_value:
                notes_value = (notes_value + " " + _UNKNOWN_INTERRUPTS).strip()
            if notes_value != (row["notes"] or ""):
                sets.append("notes = ?")
                params.append(notes_value)
            if story is not None:
                sets.append("story = ?")
                params.append(str(story))
            params.append(int(unit_id))
            conn.execute(f"UPDATE unit SET {', '.join(sets)} WHERE id = ?", params)
    return {"unit_id": unit_id, "already_closed": already_closed,
            "sync": sync(unit_id, db=path, root=root)}


def _bool(value: str) -> bool | None:
    return {"yes": True, "no": False, "unknown": None}[value]


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="python -m mistake_bank.lesson", description="上课与续课")
    parser.add_argument("--db", help="学习数据库路径；缺失时不会自动新建")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("status", help="读取进度和到期题")
    s.add_argument("--subject")
    s = sub.add_parser("due", help="查看某科到期题")
    s.add_argument("subject")
    s.add_argument("--limit", type=int, default=2)
    s = sub.add_parser("start", help="开启一个学习单元")
    s.add_argument("subject")
    s.add_argument("target")
    s.add_argument("--minutes", type=int, default=20)
    s.add_argument("--allow-open", action="store_true", help="用户明确要求另开时使用")
    s = sub.add_parser("checkpoint", help="保存课堂中的进度")
    s.add_argument("unit_id", type=int)
    for key in _FIELDS:
        s.add_argument("--" + key.replace("_", "-"))
    s = sub.add_parser("attempt", help="记录一次课堂作答")
    s.add_argument("unit_id", type=int)
    s.add_argument("question")
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--correct", action="store_true")
    group.add_argument("--wrong", action="store_true")
    s.add_argument("--topic")
    s.add_argument("--hint", type=int, default=0)
    s.add_argument("--guessed", action="store_true")
    s.add_argument("--first-try", choices=("yes", "no", "unknown"), default="unknown")
    s.add_argument("--can-explain", choices=("yes", "no", "unknown"), default="unknown")
    s.add_argument("--mistake-id", type=int)
    s.add_argument("--error-reason")
    s = sub.add_parser("review", help="同时记录复习评分和课堂作答")
    s.add_argument("unit_id", type=int)
    s.add_argument("mistake_id", type=int)
    s.add_argument("rating", type=int, choices=(0, 1, 2, 3))
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--correct", action="store_true")
    group.add_argument("--wrong", action="store_true")
    s.add_argument("--hint", type=int, default=0)
    s.add_argument("--guessed", action="store_true")
    s.add_argument("--first-try", choices=("yes", "no", "unknown"), default="unknown")
    s.add_argument("--can-explain", choices=("yes", "no", "unknown"), default="unknown")
    s.add_argument("--note")
    s = sub.add_parser("finish", help="结束、归档并备份单元")
    s.add_argument("unit_id", type=int)
    s.add_argument("--progress", required=True)
    s.add_argument("--next-step", required=True)
    for key in ("blocker", "network", "homework", "plan_item"):
        s.add_argument("--" + key.replace("_", "-"))
    s.add_argument("--completed", action="store_true", help="已完成目标时才指定")
    s.add_argument("--minutes", type=float)
    s.add_argument("--interrupts", type=int)
    s.add_argument("--recall", type=int)
    s.add_argument("--story", help="用过的故事编号（stories.md），防止一个月内重复")
    s.add_argument("--notes", help="单元备注")
    s = sub.add_parser("sync", help="重试结束单元的日志和备份")
    s.add_argument("unit_id", type=int)
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            result = status(subject=args.subject, db=args.db)
        elif args.command == "due":
            result = store.list_due(args.limit, subject=args.subject, db=_db_path(args.db))
        elif args.command == "start":
            result = start(args.subject, args.target, planned_min=args.minutes,
                           allow_open=args.allow_open, db=args.db)
        elif args.command == "checkpoint":
            result = checkpoint(args.unit_id, db=args.db, **{k: getattr(args, k) for k in _FIELDS})
        elif args.command == "attempt":
            result = attempt(args.unit_id, args.question, correct=args.correct, topic=args.topic,
                             hint_level=args.hint, guessed=args.guessed,
                             first_try=_bool(args.first_try), can_explain=_bool(args.can_explain),
                             mistake_id=args.mistake_id, error_reason=args.error_reason, db=args.db)
        elif args.command == "review":
            result = review(args.unit_id, args.mistake_id, args.rating, correct=args.correct,
                            hint_level=args.hint, guessed=args.guessed,
                            first_try=_bool(args.first_try), can_explain=_bool(args.can_explain),
                            note=args.note, db=args.db)
        elif args.command == "finish":
            result = finish(args.unit_id, progress=args.progress, next_step=args.next_step,
                            blocker=args.blocker, network=args.network, homework=args.homework,
                            plan_item=args.plan_item, completed=args.completed, actual_min=args.minutes,
                            interrupts=args.interrupts, recall=args.recall,
                            story=args.story, notes=args.notes, db=args.db)
        else:
            result = sync(args.unit_id, db=args.db)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        failures = result.get("errors", []) or result.get("sync", {}).get("errors", [])
        return 1 if failures else 0
    except (ValueError, LookupError, OSError, sqlite3.Error) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
