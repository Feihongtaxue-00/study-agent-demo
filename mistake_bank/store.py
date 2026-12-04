"""错题库的 SQLite 存储层 —— 单文件自包含实现。

本文件由原来的三份文件合并而来，只保留一个入口：

    schema.sql   →  SCHEMA_SQL 常量（建表 / 索引 / 视图）
    db.py        →  db_path / connect / transaction / init_db / session
    store.py     →  add_mistake / search_mistakes / record_review / get_stats ...

设计约束（合并后依然成立）：

* **每次调用一个短连接**。MCP server 可能在不同线程里跑工具，共享一个
  sqlite3.Connection 会踩 ``check_same_thread`` 和跨线程事务的坑；
  WAL 模式下开连接是微秒级的，短连接反而最稳。
* **所有时间戳都是 epoch 秒**。不用 TEXT 时间，避免时区/格式比较问题。
* **复习调度状态挂在 mistake 主表上**，review_log 只做流水 —— 查"今天该复习什么"
  是一次索引扫描，不需要回放历史。
* **检索用 LIKE 而不是 FTS5**。FTS5 的 unicode61 会把整串中文当一个 token
  （搜"导数"匹配不到"导数的几何意义"），trigram 又要求关键词 >= 3 字；
  LIKE 子串匹配对中文任意长度都正确，且已转义 % _ \\。
* **零依赖**：只用标准库 sqlite3，Python 3.10+ 直接可跑。
"""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# ============================================================
#  表结构（原 schema.sql）
# ============================================================

SCHEMA_SQL = """\
-- ============================================================
--  错题库 schema v2
-- ============================================================
--  v2 新增：unit（学习单元）+ attempt（每题作答流水）。
--  它们不是"错题"的一部分，而是**分母**：错题库只收错题，
--  没有 attempt 就永远算不出"独立完成率 / 首次正确率"。
--  ============================================================
--  设计要点
--  1. 所有时间戳统一为 Unix epoch 秒 (INTEGER)，与 Python time.time() 直接对齐，
--     避免 SQLite 文本时间在不同时区/格式下比较出错。
--  2. 复习调度的"当前状态"直接挂在 mistake 表上（ease / interval_days / due_at），
--     review_log 只记录历史流水。这样 "今天该复习哪些题" 是一次索引扫描，
--     不需要回放整条历史。
--  3. 标签用 tag + mistake_tag 两张表做规范化存储，支持按标签索引过滤，
--     同时便于统计 "哪个知识点错得最多"。
--  4. 全文检索用 LIKE（在 store.py 里拼装）。个人错题库量级（<5 万行）下
--     LIKE 扫描是微秒级，且对中文任意长度子串都正确 —— 而 FTS5 的
--     unicode61 分词器会把整串中文当成一个 token，trigram 又要求 >=3 字，
--     两者用在中文错题搜索上都会漏，所以这里刻意不上 FTS5。
-- ============================================================

PRAGMA foreign_keys = ON;

-- ---------- 元信息（schema 版本等） ----------
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---------- 错题主表 ----------
CREATE TABLE IF NOT EXISTS mistake (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,

    -- 内容
    subject         TEXT    NOT NULL DEFAULT 'general',   -- 学科 / 领域，如 maths
    topic           TEXT,                                  -- 知识点 / 章节，如 导数
    question        TEXT    NOT NULL,
    answer          TEXT    NOT NULL DEFAULT '',           -- 标准答案 / 解析
    my_answer       TEXT,                                  -- 当时的错误答案，方便对比复盘
    error_reason    TEXT,                                  -- 错因分类，见 ERRORS
    notes           TEXT,                                  -- 自由备注 / 心得
    source          TEXT,                                  -- 来源：某张卷子、书、题号
    difficulty      INTEGER NOT NULL DEFAULT 3
                    CHECK (difficulty BETWEEN 1 AND 5),

    -- 复习调度（SM-2 变体，见 store.py:schedule）
    state           TEXT    NOT NULL DEFAULT 'new'
                    CHECK (state IN ('new','learning','review','lapsed','mastered','suspended')),
    ease            REAL    NOT NULL DEFAULT 2.5,          -- 难度因子 EF
    interval_days   REAL    NOT NULL DEFAULT 0,            -- 当前间隔（天，可为小数：10min = 0.00694）
    repetitions     INTEGER NOT NULL DEFAULT 0,            -- 连续答对次数
    lapses          INTEGER NOT NULL DEFAULT 0,            -- 遗忘次数
    due_at          INTEGER NOT NULL,                      -- 下次应复习时间（epoch 秒）
    last_reviewed_at INTEGER,                              -- 上次复习时间，NULL 表示从未复习
    review_count    INTEGER NOT NULL DEFAULT 0,
    correct_count   INTEGER NOT NULL DEFAULT 0,            -- rating >= 2 记一次"答对"

    archived        INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mistake_due      ON mistake(due_at)      WHERE archived = 0;
CREATE INDEX IF NOT EXISTS idx_mistake_subject  ON mistake(subject, state);
CREATE INDEX IF NOT EXISTS idx_mistake_created  ON mistake(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mistake_topic    ON mistake(subject, topic);

-- updated_at 自动维护：仅当调用方没有显式改 updated_at 时才刷新，避免递归
CREATE TRIGGER IF NOT EXISTS trg_mistake_updated_at
AFTER UPDATE ON mistake
FOR EACH ROW
WHEN NEW.updated_at = OLD.updated_at
BEGIN
    UPDATE mistake
       SET updated_at = CAST(strftime('%s','now') AS INTEGER)
     WHERE id = NEW.id;
END;

-- ---------- 标签 ----------
CREATE TABLE IF NOT EXISTS tag (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS mistake_tag (
    mistake_id INTEGER NOT NULL REFERENCES mistake(id) ON DELETE CASCADE,
    tag_id     INTEGER NOT NULL REFERENCES tag(id)     ON DELETE CASCADE,
    PRIMARY KEY (mistake_id, tag_id)
);

CREATE INDEX IF NOT EXISTS idx_mistake_tag_tag ON mistake_tag(tag_id);

-- ---------- 复习流水 ----------
CREATE TABLE IF NOT EXISTS review_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    mistake_id      INTEGER NOT NULL REFERENCES mistake(id) ON DELETE CASCADE,
    reviewed_at     INTEGER NOT NULL,
    rating          INTEGER NOT NULL CHECK (rating BETWEEN 0 AND 3),  -- 0=忘了 1=勉强 2=正常 3=轻松
    state_before    TEXT,
    state_after     TEXT,
    interval_before REAL,
    interval_after  REAL,
    ease_after      REAL,
    due_after       INTEGER,
    due_before      INTEGER,
    duration_ms     INTEGER,          -- 作答耗时，便于分析"是不是粗心/超时"
    note            TEXT
);

CREATE INDEX IF NOT EXISTS idx_review_log_mistake ON review_log(mistake_id, reviewed_at DESC);
CREATE INDEX IF NOT EXISTS idx_review_log_time    ON review_log(reviewed_at DESC);

-- ---------- 学习单元（一次 20–90 分钟的课） ----------
-- 日志是给人看的，这张表是给统计看的：
-- "连续 6 个单元零中断" 这种专注力进阶判据，只能靠它算。
CREATE TABLE IF NOT EXISTS unit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    subject      TEXT    NOT NULL DEFAULT 'general',
    target       TEXT    NOT NULL,
    planned_min  INTEGER NOT NULL DEFAULT 20,
    actual_min   REAL,
    interrupts   INTEGER NOT NULL DEFAULT 0,
    recall       INTEGER,
    story        TEXT,
    notes        TEXT,
    started_at   INTEGER NOT NULL,
    ended_at     INTEGER,
    created_at   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_unit_time    ON unit(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_unit_subject ON unit(subject, started_at DESC);

-- ---------- 作答流水（每道题一行，对的错的都记） ----------
-- 这是错题库缺的那一半：错题库只回答"错在哪"，
-- attempt 回答"一共做了多少、几道是独立的、几道第一次就对"。
CREATE TABLE IF NOT EXISTS attempt (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    unit_id      INTEGER REFERENCES unit(id) ON DELETE SET NULL,
    subject      TEXT    NOT NULL DEFAULT 'general',
    topic        TEXT,
    question     TEXT    NOT NULL,
    correct      INTEGER NOT NULL DEFAULT 1,
    hint_level   INTEGER NOT NULL DEFAULT 0,
    guessed      INTEGER NOT NULL DEFAULT 0,
    independent  INTEGER NOT NULL DEFAULT 1,
    first_try    INTEGER,
    can_explain  INTEGER,
    rating       INTEGER CHECK (rating BETWEEN 0 AND 3),
    mistake_id   INTEGER REFERENCES mistake(id) ON DELETE SET NULL,
    error_reason TEXT,
    duration_ms  INTEGER,
    created_at   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempt_unit  ON attempt(unit_id, id);
CREATE INDEX IF NOT EXISTS idx_attempt_time  ON attempt(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_attempt_topic ON attempt(subject, topic);

-- ---------- 视图：到期队列 ----------
DROP VIEW IF EXISTS v_due;
CREATE VIEW v_due AS
SELECT *
  FROM mistake
 WHERE archived = 0
   AND state <> 'suspended'
   AND due_at <= CAST(strftime('%s','now') AS INTEGER)
 ORDER BY due_at ASC;

-- ---------- 视图：学科统计 ----------
DROP VIEW IF EXISTS v_subject_stats;
CREATE VIEW v_subject_stats AS
SELECT subject,
       COUNT(*)                                              AS total,
       SUM(CASE WHEN due_at <= CAST(strftime('%s','now') AS INTEGER)
                 AND state <> 'suspended' THEN 1 ELSE 0 END) AS due,
       SUM(CASE WHEN state = 'new'      THEN 1 ELSE 0 END)   AS new_count,
       SUM(CASE WHEN state = 'learning' THEN 1 ELSE 0 END)   AS learning,
       SUM(CASE WHEN state IN ('review','mastered') THEN 1 ELSE 0 END) AS reviewing,
       SUM(CASE WHEN state = 'lapsed'   THEN 1 ELSE 0 END)   AS lapsed,
       SUM(lapses)                                            AS total_lapses,
       ROUND(AVG(ease), 3)                                    AS avg_ease,
       SUM(correct_count)                                     AS correct,
       SUM(review_count)                                      AS reviews
  FROM mistake
 WHERE archived = 0
 GROUP BY subject;
"""

# ============================================================
#  连接与建表（原 db.py）
# ============================================================

PKG_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PKG_DIR.parent
DEFAULT_DB_PATH = PROJECT_DIR / "data" / "mistakes.db"

SCHEMA_VERSION = "2"


def db_path() -> Path:
    """数据库文件位置。可用环境变量 ``MISTAKE_DB`` 覆盖（便于测试或多题库）。"""
    raw = os.environ.get("MISTAKE_DB")
    if raw:
        return Path(raw).expanduser().resolve()
    return DEFAULT_DB_PATH


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(
        p,
        timeout=30.0,
        isolation_level=None,  # 关闭隐式事务，由 transaction() 显式控制
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：正常结束 COMMIT，异常 ROLLBACK。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_db(path: str | Path | None = None) -> Path:
    """幂等地建表 / 补索引 / 补列。返回数据库文件路径。"""
    p = Path(path) if path else db_path()
    conn = connect(p)
    try:
        conn.executescript(SCHEMA_SQL)
        with transaction(conn):
            _migrate(conn)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('created_at', ?)",
                (str(int(time.time())),),
            )
    finally:
        conn.close()
    return p


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """v1 → v2 的增量迁移。

    ``unit`` / ``attempt`` 两张新表由 ``SCHEMA_SQL`` 的 IF NOT EXISTS 负责；
    这里只处理 ``CREATE TABLE`` 补不上、必须 ``ALTER TABLE`` 的列。
    """
    if "due_before" not in _table_columns(conn, "review_log"):
        conn.execute("ALTER TABLE review_log ADD COLUMN due_before INTEGER")


@contextmanager
def session(path: str | Path | None = None, ensure_schema: bool = True) -> Iterator[sqlite3.Connection]:
    """一次操作一个连接。首次使用会自动建库。"""
    p = Path(path) if path else db_path()
    if ensure_schema and not p.exists():
        init_db(p)
    conn = connect(p)
    try:
        # 库文件存在但表缺失（比如手动删表 / v1 老库）时兜底
        if ensure_schema:
            have = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not {"mistake", "unit", "attempt"} <= have:
                conn.close()
                init_db(p)
                conn = connect(p)
        yield conn
    finally:
        conn.close()


def schema_version(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    return row["value"] if row else None

# ============================================================
#  业务逻辑（原 store.py）
# ============================================================

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------

#: 错因分类：键是规范值（存库），值是中文显示名（给模型/人看）
ERROR_REASONS: dict[str, str] = {
    "concept": "概念不清",
    "careless": "粗心",
    "calculation": "计算/推导错误",
    "reading": "审题错误",
    "method": "方法不当",
    "time": "超时/做不完",
    "unknown": "未归类",
}

#: 评分含义（SM-2 变体）
RATINGS: dict[int, str] = {0: "忘了", 1: "勉强", 2: "正常", 3: "轻松"}

STATES = ("new", "learning", "review", "lapsed", "mastered", "suspended")

DAY = 86400.0
EASE_MIN, EASE_MAX = 1.3, 3.0
MAX_INTERVAL_DAYS = 365.0
#: 中断次数未知时写进 unit.notes 的标记；不要用默认 0 冒充已确认的零中断。
UNKNOWN_INTERRUPTS = "[interrupts_unknown]"

#: 可以被 update_mistake 修改的列（白名单，防止 SQL 注入式字段名）
_UPDATABLE = {
    "subject", "topic", "question", "answer", "my_answer", "error_reason",
    "notes", "source", "difficulty", "due_at", "state", "archived",
}

_REASON_ALIASES: dict[str, str] = {}
for _k, _v in ERROR_REASONS.items():
    _REASON_ALIASES[_k] = _k
    _REASON_ALIASES[_v] = _k


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def now() -> int:
    return int(time.time())


def iso(ts: int | float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")


def _day_end(ts: int) -> int:
    """``ts`` 所在自然日之后的本地午夜（不含该时刻）。"""
    start = datetime.fromtimestamp(int(ts)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((start + timedelta(days=1)).timestamp())


def _unit_streaks(units: Iterable[dict[str, Any]]) -> tuple[int, int]:
    """按开始时间倒序统计已结束单元的零中断和符合升时条件的连续数。"""
    ordered = sorted(
        (u for u in units if u.get("ended_at") is not None),
        key=lambda u: (u["started_at"], u["id"]),
        reverse=True,
    )
    zero_streak = focus_streak = 0
    zero_open = focus_open = True
    for u in ordered:
        known_clean = (
            u.get("interrupts") == 0
            and UNKNOWN_INTERRUPTS not in (u.get("notes") or "")
        )
        if zero_open and known_clean:
            zero_streak += 1
        else:
            zero_open = False
        if focus_open and known_clean and u.get("recall") is not None and u["recall"] >= 2:
            focus_streak += 1
        else:
            focus_open = False
        if not zero_open and not focus_open:
            break
    return zero_streak, focus_streak


def normalize_error_reason(value: str | None) -> str | None:
    """把 "粗心" / "careless" / "  Careless " 统一成 canonical key。

    不认识的值原样小写保留，允许用户自定义错因。
    """
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    return _REASON_ALIASES.get(v, _REASON_ALIASES.get(v.lower(), v.lower()))


def _normalize_tags(tags: Iterable[str] | str | None) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = [t for t in tags.replace("，", ",").replace(";", ",").split(",")]
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        name = str(t).strip()
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _like(term: str) -> str:
    """把用户输入包成 LIKE 模式，转义 % _ \\ 以免通配符干扰。"""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# --------------------------------------------------------------------------
# 行 -> dict
# --------------------------------------------------------------------------

def _tags_for(conn: sqlite3.Connection, ids: Sequence[int]) -> dict[int, list[str]]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT mt.mistake_id AS mid, t.name AS name
              FROM mistake_tag mt
              JOIN tag t ON t.id = mt.tag_id
             WHERE mt.mistake_id IN ({marks})
             ORDER BY t.name""",
        list(ids),
    ).fetchall()
    out: dict[int, list[str]] = {i: [] for i in ids}
    for r in rows:
        out[r["mid"]].append(r["name"])
    return out


def _shape(row: sqlite3.Row, tags: list[str]) -> dict[str, Any]:
    d = dict(row)
    d["tags"] = tags
    d["difficulty_label"] = "★" * int(d["difficulty"])
    if d.get("error_reason") in ERROR_REASONS:
        d["error_reason_label"] = ERROR_REASONS[d["error_reason"]]
    else:
        d["error_reason_label"] = d.get("error_reason")
    d["due_at_iso"] = iso(d.get("due_at"))
    d["created_at_iso"] = iso(d.get("created_at"))
    d["last_reviewed_at_iso"] = iso(d.get("last_reviewed_at"))
    d["is_due"] = bool(
        not d["archived"]
        and d["state"] != "suspended"
        and d["due_at"] <= now()
    )
    return d


# --------------------------------------------------------------------------
# 写：新增
# --------------------------------------------------------------------------

def add_mistake(
    question: str,
    *,
    answer: str = "",
    subject: str = "general",
    topic: str | None = None,
    my_answer: str | None = None,
    error_reason: str | None = None,
    notes: str | None = None,
    source: str | None = None,
    difficulty: int = 3,
    tags: Iterable[str] | str | None = None,
    due_at: int | None = None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """新增一道错题。新题默认立即到期（``due_at = now``）。"""
    q = (question or "").strip()
    if not q:
        raise ValueError("question 不能为空")
    difficulty = int(difficulty)
    if not 1 <= difficulty <= 5:
        raise ValueError("difficulty 必须是 1..5 的整数")

    ts = now()
    due = int(due_at) if due_at is not None else ts

    with session(db) as conn, transaction(conn):
        cur = conn.execute(
            """INSERT INTO mistake
                   (subject, topic, question, answer, my_answer, error_reason,
                    notes, source, difficulty, state, ease, interval_days,
                    repetitions, lapses, due_at, last_reviewed_at,
                    review_count, correct_count, archived, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?, 'new', 2.5, 0, 0, 0, ?, NULL, 0, 0, 0, ?, ?)""",
            (
                (subject or "general").strip() or "general",
                topic,
                q,
                answer or "",
                my_answer,
                normalize_error_reason(error_reason),
                notes,
                source,
                difficulty,
                due,
                ts,
                ts,
            ),
        )
        mid = int(cur.lastrowid)
        _write_tags(conn, mid, _normalize_tags(tags))
    return get_mistake(mid, db=db)  # type: ignore[return-value]


def add_mistakes_bulk(items: Sequence[dict[str, Any]], db: str | Path | None = None) -> list[dict[str, Any]]:
    """批量导入（一次事务）。任一条校验失败则整体回滚。"""
    ids: list[int] = []
    ts = now()
    with session(db) as conn, transaction(conn):
        for raw in items:
            q = str(raw.get("question") or "").strip()
            if not q:
                raise ValueError("批量导入中存在空的 question")
            difficulty = int(raw.get("difficulty", 3))
            if not 1 <= difficulty <= 5:
                raise ValueError(f"difficulty 非法: {difficulty}")
            due = int(raw["due_at"]) if raw.get("due_at") is not None else ts
            cur = conn.execute(
                """INSERT INTO mistake
                       (subject, topic, question, answer, my_answer, error_reason,
                        notes, source, difficulty, state, ease, interval_days,
                        repetitions, lapses, due_at, last_reviewed_at,
                        review_count, correct_count, archived, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?, 'new', 2.5, 0, 0, 0, ?, NULL, 0, 0, 0, ?, ?)""",
                (
                    (str(raw.get("subject") or "general")).strip() or "general",
                    raw.get("topic"),
                    q,
                    raw.get("answer") or "",
                    raw.get("my_answer"),
                    normalize_error_reason(raw.get("error_reason")),
                    raw.get("notes"),
                    raw.get("source"),
                    difficulty,
                    due,
                    ts,
                    ts,
                ),
            )
            mid = int(cur.lastrowid)
            ids.append(mid)
            _write_tags(conn, mid, _normalize_tags(raw.get("tags")))
    return get_mistakes(ids, db=db)


def _write_tags(conn: sqlite3.Connection, mistake_id: int, tags: Sequence[str]) -> None:
    conn.execute("DELETE FROM mistake_tag WHERE mistake_id = ?", (mistake_id,))
    for name in tags:
        conn.execute("INSERT OR IGNORE INTO tag(name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tag WHERE name = ? COLLATE NOCASE", (name,)).fetchone()["id"]
        conn.execute(
            "INSERT OR IGNORE INTO mistake_tag(mistake_id, tag_id) VALUES (?, ?)",
            (mistake_id, tag_id),
        )


# --------------------------------------------------------------------------
# 读
# --------------------------------------------------------------------------

def get_mistake(mistake_id: int, db: str | Path | None = None) -> dict[str, Any] | None:
    with session(db) as conn:
        row = conn.execute("SELECT * FROM mistake WHERE id = ?", (int(mistake_id),)).fetchone()
        if row is None:
            return None
        tags = _tags_for(conn, [int(mistake_id)]).get(int(mistake_id), [])
        return _shape(row, tags)


def get_mistakes(ids: Sequence[int], db: str | Path | None = None) -> list[dict[str, Any]]:
    if not ids:
        return []
    ids = [int(i) for i in ids]
    marks = ",".join("?" * len(ids))
    with session(db) as conn:
        rows = conn.execute(f"SELECT * FROM mistake WHERE id IN ({marks})", ids).fetchall()
        tagmap = _tags_for(conn, ids)
    by_id = {r["id"]: _shape(r, tagmap.get(r["id"], [])) for r in rows}
    return [by_id[i] for i in ids if i in by_id]


def _build_filters(
    *,
    query: str | None,
    subject: str | None,
    tags: Sequence[str] | None,
    state: str | None,
    error_reason: str | None,
    topic: str | None,
    difficulty_min: int | None,
    difficulty_max: int | None,
    include_archived: bool,
    due_only: bool,
) -> tuple[str, list[Any], str, list[Any]]:
    where: list[str] = []
    params: list[Any] = []

    if not include_archived:
        where.append("m.archived = 0")
    if subject:
        where.append("m.subject = ?")
        params.append(subject.strip())
    if topic:
        where.append("IFNULL(m.topic,'') LIKE ? ESCAPE '\\'")
        params.append(_like(topic.strip()))
    if state:
        if state not in STATES:
            raise ValueError(f"state 必须是 {STATES} 之一")
        where.append("m.state = ?")
        params.append(state)
    if error_reason:
        where.append("m.error_reason = ?")
        params.append(normalize_error_reason(error_reason))
    if difficulty_min is not None:
        where.append("m.difficulty >= ?")
        params.append(int(difficulty_min))
    if difficulty_max is not None:
        where.append("m.difficulty <= ?")
        params.append(int(difficulty_max))
    if due_only:
        where.append("m.state <> 'suspended' AND m.due_at <= ?")
        params.append(now())

    for t in _normalize_tags(tags):
        where.append(
            """EXISTS (SELECT 1 FROM mistake_tag mt JOIN tag tg ON tg.id = mt.tag_id
                        WHERE mt.mistake_id = m.id AND tg.name = ? COLLATE NOCASE)"""
        )
        params.append(t)

    order_params: list[Any] = []
    if query:
        pat = _like(query.strip())
        where.append(
            "(m.question LIKE ? ESCAPE '\\' OR IFNULL(m.answer,'') LIKE ? ESCAPE '\\' "
            " OR IFNULL(m.topic,'') LIKE ? ESCAPE '\\' OR IFNULL(m.notes,'') LIKE ? ESCAPE '\\' "
            " OR IFNULL(m.error_reason,'') LIKE ? ESCAPE '\\')"
        )
        params.extend([pat] * 5)
        # 题干命中 > 知识点命中 > 解析命中 > 其它
        order = (
            "CASE WHEN m.question LIKE ? ESCAPE '\\' THEN 0 "
            "     WHEN IFNULL(m.topic,'') LIKE ? ESCAPE '\\' THEN 1 "
            "     WHEN IFNULL(m.answer,'') LIKE ? ESCAPE '\\' THEN 2 ELSE 3 END, m.due_at ASC"
        )
        order_params = [pat, pat, pat]
    else:
        order = "m.due_at ASC"

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    return where_sql, params + order_params, order, params


def search_mistakes(
    query: str | None = None,
    *,
    subject: str | None = None,
    tags: Sequence[str] | None = None,
    state: str | None = None,
    error_reason: str | None = None,
    topic: str | None = None,
    difficulty_min: int | None = None,
    difficulty_max: int | None = None,
    include_archived: bool = False,
    due_only: bool = False,
    limit: int = 20,
    offset: int = 0,
    order_by: str = "auto",
    db: str | Path | None = None,
) -> dict[str, Any]:
    """组合条件检索。``query`` 走 LIKE 子串匹配（对中文安全）。

    ``order_by``: auto | due | created | difficulty | lapses
    """
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    where_sql, tail_params, auto_order, base_params = _build_filters(
        query=query, subject=subject, tags=tags, state=state,
        error_reason=error_reason, topic=topic,
        difficulty_min=difficulty_min, difficulty_max=difficulty_max,
        include_archived=include_archived, due_only=due_only,
    )
    where_params = base_params

    order_map = {
        "due": "m.due_at ASC",
        "created": "m.created_at DESC",
        "difficulty": "m.difficulty DESC, m.due_at ASC",
        "lapses": "m.lapses DESC, m.due_at ASC",
        "auto": auto_order,
    }
    order_sql = order_map.get(order_by, auto_order)
    # 只有实际用到 auto 排序（含 CASE 里那 3 个 ?）时才追加这部分参数，
    # 否则 query + order_by="due" 会多传参数导致 sqlite3 报错
    order_extra = tail_params[len(base_params):] if (query and order_sql == auto_order) else []

    with session(db) as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM mistake m {where_sql}", where_params
        ).fetchone()["n"]
        rows = conn.execute(
            f"SELECT m.* FROM mistake m {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            where_params + order_extra + [limit, offset],
        ).fetchall()
        ids = [r["id"] for r in rows]
        tagmap = _tags_for(conn, ids)

    return {
        "total": total,
        "count": len(rows),
        "limit": limit,
        "offset": offset,
        "items": [_shape(r, tagmap.get(r["id"], [])) for r in rows],
    }


def list_due(
    limit: int = 20,
    *,
    subject: str | None = None,
    tags: Sequence[str] | None = None,
    include_new: bool = True,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """今天该复习的题（按到期时间升序，最先到期的先做）。"""
    where = ["m.archived = 0", "m.state <> 'suspended'", "m.due_at <= ?"]
    params: list[Any] = [now()]
    if subject:
        where.append("m.subject = ?")
        params.append(subject.strip())
    if not include_new:
        where.append("m.state <> 'new'")
    for t in _normalize_tags(tags):
        where.append(
            """EXISTS (SELECT 1 FROM mistake_tag mt JOIN tag tg ON tg.id = mt.tag_id
                        WHERE mt.mistake_id = m.id AND tg.name = ? COLLATE NOCASE)"""
        )
        params.append(t)

    sql_where = " AND ".join(where)
    with session(db) as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM mistake m WHERE {sql_where}", params).fetchone()["n"]
        rows = conn.execute(
            f"SELECT m.* FROM mistake m WHERE {sql_where} ORDER BY m.due_at ASC LIMIT ?",
            params + [max(1, min(int(limit), 200))],
        ).fetchall()
        ids = [r["id"] for r in rows]
        tagmap = _tags_for(conn, ids)

    return {
        "total_due": total,
        "count": len(rows),
        "items": [_shape(r, tagmap.get(r["id"], [])) for r in rows],
    }


# --------------------------------------------------------------------------
# 写：更新 / 删除
# --------------------------------------------------------------------------

def update_mistake(
    mistake_id: int,
    *,
    tags: Iterable[str] | str | None = None,
    db: str | Path | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """局部更新。``tags`` 传空列表表示清空标签；不传表示保持原样。"""
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"不可修改的字段: {sorted(unknown)}")

    sets: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key == "difficulty":
            value = int(value)
            if not 1 <= value <= 5:
                raise ValueError("difficulty 必须是 1..5 的整数")
        if key == "error_reason":
            value = normalize_error_reason(value)
        if key == "state":
            if value not in STATES:
                raise ValueError(f"state 必须是 {STATES} 之一")
        if key == "question":
            value = str(value).strip()
            if not value:
                raise ValueError("question 不能为空")
        sets.append(f"{key} = ?")
        params.append(value)

    with session(db) as conn, transaction(conn):
        row = conn.execute("SELECT id FROM mistake WHERE id = ?", (int(mistake_id),)).fetchone()
        if row is None:
            raise LookupError(f"错题 {mistake_id} 不存在")
        if sets:
            params.append(int(mistake_id))
            conn.execute(f"UPDATE mistake SET {', '.join(sets)} WHERE id = ?", params)
        if tags is not None:
            _write_tags(conn, int(mistake_id), _normalize_tags(tags))
    return get_mistake(mistake_id, db=db)  # type: ignore[return-value]


def archive_mistake(mistake_id: int, archived: bool = True, db: str | Path | None = None) -> bool:
    """归档 / 取消归档。比删除温和，保留统计与历史。"""
    with session(db) as conn, transaction(conn):
        cur = conn.execute(
            "UPDATE mistake SET archived = ?, updated_at = ? WHERE id = ?",
            (1 if archived else 0, now(), int(mistake_id)),
        )
    return cur.rowcount > 0


def delete_mistake(mistake_id: int, db: str | Path | None = None) -> bool:
    """物理删除（连带标签关联和复习流水，靠外键 CASCADE）。不可恢复。"""
    with session(db) as conn, transaction(conn):
        cur = conn.execute("DELETE FROM mistake WHERE id = ?", (int(mistake_id),))
    return cur.rowcount > 0


# --------------------------------------------------------------------------
# 复习调度
# --------------------------------------------------------------------------

def schedule(
    ease: float,
    interval_days: float,
    repetitions: int,
    lapses: int,
    state: str,
    rating: int,
) -> tuple[float, float, int, int, str]:
    """SM-2 变体。返回 ``(ease, interval_days, repetitions, lapses, state)``。

    与原始 SM-2 的差异（按"20 分钟单元、到点必停"的节奏校准）：

    * ``rating=0``（忘了）→ **次日**重来。原版给 10 分钟，但单元结束就散了，
      10 分钟后的重问几乎不会发生，只会让 due_at 永远过期、准时率失真。
    * ``rating=1``（勉强）→ 也是次日，之后每次 ×1.2 慢慢拉长。
    * 间隔上限 365 天，避免长期不复习。
    * interval >= 60 天进入 ``mastered``（仍会到期，只是状态标记）。
    """
    rating = int(rating)
    if rating not in (0, 1, 2, 3):
        raise ValueError("rating 必须是 0(忘了) / 1(勉强) / 2(正常) / 3(轻松)")

    if rating == 0:
        ease = max(EASE_MIN, ease - 0.20)
        lapses += 1
        repetitions = 0
        interval_days = 1.0  # 次日重来（原版 10 分钟，在单元制里不可执行）
        state = "lapsed" if state in ("review", "mastered") else "learning"
    elif rating == 1:
        ease = max(EASE_MIN, ease - 0.15)
        repetitions += 1
        interval_days = max(1.0, interval_days * 1.2)
        state = "review"
    elif rating == 2:
        repetitions += 1
        if repetitions <= 1:
            interval_days = 1.0
        elif repetitions == 2:
            interval_days = 3.0
        else:
            interval_days = min(MAX_INTERVAL_DAYS, max(1.0, interval_days * ease))
        state = "review"
    else:
        ease = min(EASE_MAX, ease + 0.15)
        repetitions += 2
        if interval_days < 4.0:
            interval_days = 4.0
        else:
            interval_days = min(MAX_INTERVAL_DAYS, max(4.0, interval_days * ease * 1.3))
        state = "review"

    if state == "review" and interval_days >= 60:
        state = "mastered"
    return round(ease, 4), round(interval_days, 6), repetitions, lapses, state


def _record_review_in_transaction(
    conn: sqlite3.Connection,
    mistake_id: int,
    rating: int,
    ts: int,
    note: str | None,
    duration_ms: int | None,
) -> sqlite3.Row:
    """在调用方持有的事务中更新复习调度，返回更新前的题目。"""
    row = conn.execute("SELECT * FROM mistake WHERE id = ?", (int(mistake_id),)).fetchone()
    if row is None:
        raise LookupError(f"错题 {mistake_id} 不存在")
    if row["archived"]:
        raise ValueError(f"错题 {mistake_id} 已归档，请先取消归档再复习")

    ease, interval, reps, lapses, state = schedule(
        row["ease"], row["interval_days"], row["repetitions"],
        row["lapses"], row["state"], int(rating),
    )
    due = ts + int(round(interval * DAY))
    correct = 1 if int(rating) >= 2 else 0
    conn.execute(
        """UPDATE mistake
              SET ease = ?, interval_days = ?, repetitions = ?, lapses = ?,
                  state = ?, due_at = ?, last_reviewed_at = ?,
                  review_count = review_count + 1,
                  correct_count = correct_count + ?,
                  updated_at = ?
            WHERE id = ?""",
        (ease, interval, reps, lapses, state, due, ts, correct, ts, int(mistake_id)),
    )
    conn.execute(
        """INSERT INTO review_log
               (mistake_id, reviewed_at, rating, state_before, state_after,
                interval_before, interval_after, ease_after, due_after, due_before,
                duration_ms, note)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            int(mistake_id), ts, int(rating), row["state"], state,
            row["interval_days"], interval, ease, due, row["due_at"], duration_ms, note,
        ),
    )
    return row


def _review_result(mistake_id: int, rating: int, db: str | Path | None) -> dict[str, Any]:
    result = get_mistake(int(mistake_id), db=db)
    assert result is not None
    return {
        "id": result["id"],
        "rating": int(rating),
        "rating_label": RATINGS[int(rating)],
        "state": result["state"],
        "interval_days": result["interval_days"],
        "ease": result["ease"],
        "due_at": result["due_at"],
        "due_at_iso": result["due_at_iso"],
        "review_count": result["review_count"],
        "mistake": result,
    }


def record_review(
    mistake_id: int,
    rating: int,
    *,
    note: str | None = None,
    duration_ms: int | None = None,
    reviewed_at: int | None = None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """记录一次复习并推进调度。返回该题的新状态和下次到期时间。"""
    ts = int(reviewed_at) if reviewed_at is not None else now()
    with session(db) as conn, transaction(conn):
        _record_review_in_transaction(conn, mistake_id, rating, ts, note, duration_ms)
    return _review_result(mistake_id, rating, db)


def review_history(mistake_id: int, limit: int = 20, db: str | Path | None = None) -> list[dict[str, Any]]:
    with session(db) as conn:
        rows = conn.execute(
            "SELECT * FROM review_log WHERE mistake_id = ? ORDER BY reviewed_at DESC, id DESC LIMIT ?",
            (int(mistake_id), max(1, min(int(limit), 200))),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["reviewed_at_iso"] = iso(d["reviewed_at"])
        d["rating_label"] = RATINGS.get(d["rating"])
        out.append(d)
    return out


# --------------------------------------------------------------------------
# 单元（unit）与作答流水（attempt）
# --------------------------------------------------------------------------

#: 单元内作答的聚合列（get_unit / list_units 共用）
_UNIT_AGG = """SELECT COUNT(*)                                          AS attempts,
                      SUM(CASE WHEN correct     = 1 THEN 1 ELSE 0 END) AS correct,
                      SUM(CASE WHEN independent = 1 THEN 1 ELSE 0 END) AS independent,
                      SUM(CASE WHEN first_try   = 1 THEN 1 ELSE 0 END) AS first_try,
                      COUNT(first_try)                                 AS first_try_known,
                      SUM(CASE WHEN can_explain = 1 THEN 1 ELSE 0 END) AS can_explain,
                      SUM(CASE WHEN hint_level  > 0 THEN 1 ELSE 0 END) AS hinted,
                      SUM(CASE WHEN guessed     = 1 THEN 1 ELSE 0 END) AS guessed
                 FROM attempt WHERE unit_id = ?"""


def _rates(agg: dict[str, Any]) -> dict[str, Any]:
    """首次正确率只使用有 first_try 记录的作答；其余比例以总题数为分母。"""
    n = agg.get("attempts") or 0
    first_known = agg.get("first_try_known") or 0

    def r(k: str) -> float | None:
        return round((agg.get(k) or 0) / n, 4) if n else None

    return {
        "attempts": n,
        "correct": agg.get("correct") or 0,
        "accuracy": r("correct"),
        "independent": agg.get("independent") or 0,
        "independent_rate": r("independent"),
        "first_try": agg.get("first_try") or 0,
        "first_try_known": first_known,
        "first_try_missing": n - first_known,
        "first_try_rate": round((agg.get("first_try") or 0) / first_known, 4) if first_known else None,
        "can_explain": agg.get("can_explain") or 0,
        "explain_rate": r("can_explain"),
        "hinted": agg.get("hinted") or 0,
        "guessed": agg.get("guessed") or 0,
    }


def _shape_unit(row: sqlite3.Row, agg: dict[str, Any] | None = None) -> dict[str, Any]:
    d = dict(row)
    d["started_at_iso"] = iso(d.get("started_at"))
    d["ended_at_iso"] = iso(d.get("ended_at"))
    d["open"] = d.get("ended_at") is None
    if agg is not None:
        d["stats"] = _rates(agg)
    return d


def start_unit(
    subject: str,
    target: str,
    *,
    planned_min: int = 20,
    allow_open: bool = False,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """开一个学习单元。``target`` 是"今天只解决的那一个点"，必须能写成一句话。

    默认拒绝在已有未结束单元时再开一个；只有用户明确选择时才传
    ``allow_open=True``。课程入口 ``lesson.start`` 和 MCP 也遵守这一约束。
    """
    t = (target or "").strip()
    if not t:
        raise ValueError("target 不能为空：一个单元只解决一个点，写不出一句话说明靶子还没定")
    planned = int(planned_min)
    if not 5 <= planned <= 180:
        raise ValueError("planned_min 应在 5..180 之间")
    ts = now()
    with session(db) as conn, transaction(conn):
        if not allow_open:
            existing = conn.execute(
                "SELECT id, subject, target FROM unit WHERE ended_at IS NULL ORDER BY id"
            ).fetchall()
            if existing:
                ids = ", ".join(
                    f"#{r['id']} {r['subject']} {r['target']}" for r in existing
                )
                raise ValueError(f"已有未结束单元：{ids}；先恢复，或显式允许另开。")
        cur = conn.execute(
            """INSERT INTO unit(subject, target, planned_min, actual_min, interrupts,
                                recall, story, notes, started_at, ended_at, created_at)
               VALUES (?,?,?,NULL,0,NULL,NULL,NULL,?,NULL,?)""",
            ((subject or "general").strip() or "general", t, planned, ts, ts),
        )
        uid = int(cur.lastrowid)
    return get_unit(uid, db=db)  # type: ignore[return-value]


def log_attempt(
    question: str,
    *,
    unit_id: int | None = None,
    subject: str | None = None,
    topic: str | None = None,
    correct: bool = True,
    hint_level: int = 0,
    guessed: bool = False,
    first_try: bool | None = None,
    can_explain: bool | None = None,
    rating: int | None = None,
    mistake_id: int | None = None,
    error_reason: str | None = None,
    duration_ms: int | None = None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """记录一道题的作答（对的错的都记，这是所有比例的分母）。

    ``independent`` 是**派生字段**：只有"答对 + 没用提示 + 不是猜的"才算独立完成。
    猜对不算独立完成，而且**必须进错题库**（agent.md §7.2）——返回里的
    ``suggest_mistake`` 就是提醒这一步。
    """
    q = (question or "").strip()
    if not q:
        raise ValueError("question 不能为空")
    hint = int(hint_level)
    if hint not in (0, 1, 2, 3):
        raise ValueError("hint_level 只能是 0(无提示)/1(指方向)/2(关键一步)/3(完整示范)")
    if rating is not None and int(rating) not in (0, 1, 2, 3):
        raise ValueError("rating 只能是 0(忘了)/1(勉强)/2(正常)/3(轻松)")

    ok = 1 if correct else 0
    guess = 1 if guessed else 0
    independent = 1 if (ok and hint == 0 and not guess) else 0

    with session(db) as conn, transaction(conn):
        if unit_id is not None:
            row = conn.execute(
                "SELECT subject, ended_at FROM unit WHERE id = ?", (int(unit_id),)
            ).fetchone()
            if row is None:
                raise LookupError(f"单元 {unit_id} 不存在")
            if row["ended_at"] is not None:
                raise ValueError(f"单元 {unit_id} 已结束，不能再记录作答")
            subj = (subject or row["subject"] or "general").strip() or "general"
        else:
            subj = (subject or "general").strip() or "general"
        if mistake_id is not None:
            if conn.execute("SELECT 1 FROM mistake WHERE id = ?", (int(mistake_id),)).fetchone() is None:
                raise LookupError(f"错题 {mistake_id} 不存在")
        ts = now()
        cur = conn.execute(
            """INSERT INTO attempt(unit_id, subject, topic, question, correct,
                                   hint_level, guessed, independent, first_try,
                                   can_explain, rating, mistake_id, error_reason,
                                   duration_ms, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                int(unit_id) if unit_id is not None else None, subj, topic, q, ok,
                hint, guess, independent,
                None if first_try is None else (1 if first_try else 0),
                None if can_explain is None else (1 if can_explain else 0),
                None if rating is None else int(rating),
                int(mistake_id) if mistake_id is not None else None,
                normalize_error_reason(error_reason), duration_ms, ts,
            ),
        )
        rid = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM attempt WHERE id = ?", (rid,)).fetchone()

    d = dict(row)
    d["created_at_iso"] = iso(d["created_at"])
    d["correct"] = bool(d["correct"])
    d["independent"] = bool(d["independent"])
    d["guessed"] = bool(d["guessed"])
    d["first_try"] = None if d["first_try"] is None else bool(d["first_try"])
    d["can_explain"] = None if d["can_explain"] is None else bool(d["can_explain"])
    # 答错或猜对 → 按 §7.2 必须先确认再入库，这里只给提示，不自动写
    d["suggest_mistake"] = bool((not ok) or guess)
    return d


def review_attempt(
    mistake_id: int,
    rating: int,
    *,
    unit_id: int | None = None,
    correct: bool = True,
    hint_level: int = 0,
    guessed: bool = False,
    first_try: bool | None = None,
    can_explain: bool | None = None,
    note: str | None = None,
    duration_ms: int | None = None,
    reviewed_at: int | None = None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """原子地复习错题并记录一次关联作答，失败时两部分一起回滚。

    题干、学科、知识点和错因从错题取；评分与答对与否分别记录，
    例如猜对可用 ``correct=True, guessed=True, rating=1``。
    """
    hint = int(hint_level)
    if hint not in (0, 1, 2, 3):
        raise ValueError("hint_level 只能是 0(无提示)/1(指方向)/2(关键一步)/3(完整示范)")
    rating = int(rating)
    if rating not in (0, 1, 2, 3):
        raise ValueError("rating 只能是 0(忘了)/1(勉强)/2(正常)/3(轻松)")
    ts = int(reviewed_at) if reviewed_at is not None else now()
    ok, guess = int(bool(correct)), int(bool(guessed))
    independent = int(bool(ok and hint == 0 and not guess))
    with session(db) as conn, transaction(conn):
        if unit_id is not None:
            unit = conn.execute("SELECT ended_at FROM unit WHERE id = ?", (int(unit_id),)).fetchone()
            if unit is None:
                raise LookupError(f"单元 {unit_id} 不存在")
            if unit["ended_at"] is not None:
                raise ValueError(f"单元 {unit_id} 已结束")
        row = _record_review_in_transaction(conn, mistake_id, rating, ts, note, duration_ms)
        cur = conn.execute(
            """INSERT INTO attempt(unit_id, subject, topic, question, correct,
                                   hint_level, guessed, independent, first_try,
                                   can_explain, rating, mistake_id, error_reason,
                                   duration_ms, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                int(unit_id) if unit_id is not None else None,
                row["subject"], row["topic"], row["question"], ok, hint, guess, independent,
                None if first_try is None else int(bool(first_try)),
                None if can_explain is None else int(bool(can_explain)),
                rating, int(mistake_id), row["error_reason"], duration_ms, ts,
            ),
        )
        attempt = dict(conn.execute("SELECT * FROM attempt WHERE id = ?", (cur.lastrowid,)).fetchone())
    attempt["created_at_iso"] = iso(attempt["created_at"])
    for key in ("correct", "independent", "guessed"):
        attempt[key] = bool(attempt[key])
    for key in ("first_try", "can_explain"):
        attempt[key] = None if attempt[key] is None else bool(attempt[key])
    attempt["suggest_mistake"] = False  # 该次作答已经关联现有错题
    return {"review": _review_result(mistake_id, rating, db), "attempt": attempt}


def get_unit(
    unit_id: int,
    *,
    include_attempts: bool = True,
    db: str | Path | None = None,
) -> dict[str, Any] | None:
    """取一个单元 + 聚合统计（可选带每道题的流水）。"""
    with session(db) as conn:
        row = conn.execute("SELECT * FROM unit WHERE id = ?", (int(unit_id),)).fetchone()
        if row is None:
            return None
        agg = dict(conn.execute(_UNIT_AGG, (int(unit_id),)).fetchone())
        attempts: list[dict[str, Any]] = []
        if include_attempts:
            attempts = []
            for r in conn.execute(
                "SELECT * FROM attempt WHERE unit_id = ? ORDER BY id", (int(unit_id),)
            ):
                a = dict(r)
                a["created_at_iso"] = iso(a["created_at"])
                a["correct"] = bool(a["correct"])
                a["independent"] = bool(a["independent"])
                a["guessed"] = bool(a["guessed"])
                a["first_try"] = None if a["first_try"] is None else bool(a["first_try"])
                a["can_explain"] = None if a["can_explain"] is None else bool(a["can_explain"])
                attempts.append(a)
    out = _shape_unit(row, agg)
    out["attempts"] = attempts
    return out


def end_unit(
    unit_id: int,
    *,
    actual_min: float | None = None,
    interrupts: int | None = None,
    recall: int | None = None,
    story: str | None = None,
    notes: str | None = None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """结束单元：补时长、中断次数、事后复述质量，返回聚合结果。

    ``actual_min`` 不传时记为未知，不再按"开始到现在的墙钟时间"估算——
    跨对话的长暂停会被算成学习时间。中断次数未知时会在 notes 写
    ``[interrupts_unknown]``，避免默认 0 被当成已确认的零中断。
    """
    if recall is not None and int(recall) not in (0, 1, 2, 3):
        raise ValueError("recall 只能是 0..3（0 讲不出 / 3 讲得很顺）")
    if interrupts is not None and int(interrupts) < 0:
        raise ValueError("interrupts 不能为负")
    if actual_min is not None and not 0 <= float(actual_min) <= 1440:
        raise ValueError("actual_min 应在 0..1440 分钟之间；未知请省略")

    ts = now()
    with session(db) as conn, transaction(conn):
        row = conn.execute("SELECT * FROM unit WHERE id = ?", (int(unit_id),)).fetchone()
        if row is None:
            raise LookupError(f"单元 {unit_id} 不存在")
        if row["ended_at"] is not None:
            raise ValueError(f"单元 {unit_id} 已结束，不能重复结束")

        sets = ["actual_min = ?", "ended_at = ?"]
        params: list[Any] = [None if actual_min is None else float(actual_min), ts]
        if interrupts is not None:
            sets.append("interrupts = ?")
            params.append(int(interrupts))
        if recall is not None:
            sets.append("recall = ?")
            params.append(int(recall))
        if story is not None:
            sets.append("story = ?")
            params.append(str(story))

        notes_value = row["notes"] or ""
        if notes is not None:
            notes_value = notes
        if interrupts is None and UNKNOWN_INTERRUPTS not in notes_value:
            notes_value = (notes_value + " " + UNKNOWN_INTERRUPTS).strip()
        if notes_value != (row["notes"] or ""):
            sets.append("notes = ?")
            params.append(notes_value)

        params.append(int(unit_id))
        conn.execute(f"UPDATE unit SET {', '.join(sets)} WHERE id = ?", params)
    return get_unit(unit_id, include_attempts=False, db=db)  # type: ignore[return-value]


def list_units(
    days: int = 14,
    *,
    subject: str | None = None,
    limit: int = 50,
    db: str | Path | None = None,
) -> list[dict[str, Any]]:
    """最近 ``days`` 天的单元（新 → 旧），每个带聚合统计。"""
    since = now() - max(1, int(days)) * 86400
    where = ["started_at >= ?"]
    params: list[Any] = [since]
    if subject:
        where.append("subject = ?")
        params.append(subject.strip())
    sql = f"SELECT * FROM unit WHERE {' AND '.join(where)} ORDER BY started_at DESC LIMIT ?"
    with session(db) as conn:
        rows = conn.execute(sql, params + [max(1, min(int(limit), 200))]).fetchall()
        out = []
        for r in rows:
            agg = dict(conn.execute(_UNIT_AGG, (int(r["id"]),)).fetchone())
            out.append(_shape_unit(r, agg))
    return out


def search_attempts(
    query: str | None = None,
    *,
    subject: str | None = None,
    topic: str | None = None,
    correct: bool | None = None,
    independent: bool | None = None,
    days: int = 30,
    limit: int = 20,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """检索作答流水。``topic="网络-A↔B"`` 就是"查某条边最近问过没有"。"""
    since = now() - max(1, int(days)) * 86400
    where = ["created_at >= ?"]
    params: list[Any] = [since]
    if subject:
        where.append("subject = ?")
        params.append(subject.strip())
    if topic:
        where.append("IFNULL(topic,'') LIKE ? ESCAPE '\\'")
        params.append(_like(topic.strip()))
    if correct is not None:
        where.append("correct = ?")
        params.append(1 if correct else 0)
    if independent is not None:
        where.append("independent = ?")
        params.append(1 if independent else 0)
    if query:
        pat = _like(query.strip())
        where.append("(question LIKE ? ESCAPE '\\' OR IFNULL(topic,'') LIKE ? ESCAPE '\\')")
        params.extend([pat, pat])

    sql_where = " AND ".join(where)
    with session(db) as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM attempt WHERE {sql_where}", params
        ).fetchone()["n"]
        rows = conn.execute(
            f"SELECT * FROM attempt WHERE {sql_where} ORDER BY created_at DESC, id DESC LIMIT ?",
            params + [max(1, min(int(limit), 200))],
        ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        d["created_at_iso"] = iso(d["created_at"])
        d["correct"] = bool(d["correct"])
        d["independent"] = bool(d["independent"])
        d["guessed"] = bool(d["guessed"])
        d["first_try"] = None if d["first_try"] is None else bool(d["first_try"])
        d["can_explain"] = None if d["can_explain"] is None else bool(d["can_explain"])
        items.append(d)
    return {"total": total, "count": len(items), "days": int(days), "items": items}


def get_practice_stats(
    days: int = 30,
    *,
    subject: str | None = None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """周复盘要的三个指标（agent.md §4.6）在这里一次算完。

    * 单元数 / 分钟 / 中断 / 复述 —— 只统计窗口内已结束的单元
    * 独立完成率 —— 已结束单元（或无单元）的 attempt 中"答对 + 无提示 + 非猜"的比例
    * 首次正确率 —— 已记录 first_try 的作答中第一次就答对的比例
    * 复习准时率 —— 已完成且记录到期时间的复习中，当天或之前完成的比例
    * overdue_pending —— 截至当前仍未完成且已过到期自然日的题数
    """
    ts = now()
    since = ts - max(1, int(days)) * 86400
    subj_clause = " AND subject = ?" if subject else ""
    sp: list[Any] = [subject] if subject else []

    with session(db) as conn:
        units = conn.execute(
            f"""SELECT COUNT(*) AS n,
                       SUM(COALESCE(actual_min, 0)) AS minutes,
                       AVG(actual_min) AS avg_min,
                       SUM(interrupts) AS interrupts,
                       AVG(recall) AS avg_recall
                  FROM unit WHERE ended_at IS NOT NULL AND started_at >= ?{subj_clause}""",
            [since] + sp,
        ).fetchone()
        open_units = conn.execute(
            f"""SELECT COUNT(*) AS n FROM unit
                 WHERE ended_at IS NULL AND started_at >= ?{subj_clause}""",
            [since] + sp,
        ).fetchone()["n"] or 0

        attempts_subject = " AND a.subject = ?" if subject else ""
        agg = dict(conn.execute(
            f"""SELECT COUNT(*)                                          AS attempts,
                       SUM(CASE WHEN a.correct     = 1 THEN 1 ELSE 0 END) AS correct,
                       SUM(CASE WHEN a.independent = 1 THEN 1 ELSE 0 END) AS independent,
                       SUM(CASE WHEN a.first_try   = 1 THEN 1 ELSE 0 END) AS first_try,
                       COUNT(a.first_try)                                 AS first_try_known,
                       SUM(CASE WHEN a.can_explain = 1 THEN 1 ELSE 0 END) AS can_explain,
                       SUM(CASE WHEN a.hint_level  > 0 THEN 1 ELSE 0 END) AS hinted,
                       SUM(CASE WHEN a.guessed     = 1 THEN 1 ELSE 0 END) AS guessed
                  FROM attempt a LEFT JOIN unit u ON u.id = a.unit_id
                 WHERE a.created_at >= ?
                   AND (a.unit_id IS NULL OR u.ended_at IS NOT NULL){attempts_subject}""",
            [since] + sp,
        ).fetchone())

        review_subject = " AND m.subject = ?" if subject else ""
        completed = conn.execute(
            f"""SELECT r.reviewed_at, r.due_before
                  FROM review_log r JOIN mistake m ON m.id = r.mistake_id
                 WHERE r.reviewed_at >= ? AND m.archived = 0{review_subject}""",
            [since] + sp,
        ).fetchall()
        pending = conn.execute(
            f"""SELECT due_at FROM mistake
                 WHERE archived = 0 AND state <> 'suspended' AND due_at <= ?{subj_clause}""",
            [ts] + sp,
        ).fetchall()

        streak_rows = [dict(r) for r in conn.execute(
            f"""SELECT id, started_at, ended_at, interrupts, recall, notes FROM unit
                 WHERE ended_at IS NOT NULL{subj_clause}
                 ORDER BY started_at DESC, id DESC""",
            sp,
        )]

    punct = [r for r in completed if r["due_before"] is not None]
    on_time = sum(1 for r in punct if int(r["reviewed_at"]) < _day_end(int(r["due_before"])))
    due_total = len(punct)
    overdue_pending = sum(1 for r in pending if ts >= _day_end(int(r["due_at"])))
    zero_streak, focus_streak = _unit_streaks(streak_rows)

    n_units = units["n"] or 0
    stats = _rates(agg)
    stats.update({
        "window_days": int(days),
        "subject": subject or "all",
        "units": n_units,
        "open_units": open_units,
        "minutes": round(units["minutes"] or 0.0, 1),
        "avg_unit_min": round(units["avg_min"], 1) if units["avg_min"] is not None else None,
        "interrupts": units["interrupts"] or 0,
        "avg_recall": round(units["avg_recall"], 2) if units["avg_recall"] is not None else None,
        # 旧调用者把 clean_streak >= 6 当作升时条件，因此收紧为同时满足复述。
        "clean_streak": focus_streak,
        "focus_streak": focus_streak,
        "zero_interrupt_streak": zero_streak,
        "on_time": on_time,
        "due_total": due_total,
        "completed_reviews": len(completed),
        "missing_due_before": len(completed) - due_total,
        "on_time_rate": round(on_time / due_total, 4) if due_total else None,
        "due_pending": len(pending),
        "overdue_pending": overdue_pending,
    })
    return stats


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------

def get_stats(subject: str | None = None, db: str | Path | None = None) -> dict[str, Any]:
    """给 Agent 用的"学情快照"：总量、到期量、分学科、错因分布、薄弱标签、近期正确率。"""
    ts = now()
    with session(db) as conn:
        subj_clause = " AND subject = ?" if subject else ""
        sp: list[Any] = [subject] if subject else []

        overview = conn.execute(
            f"""SELECT COUNT(*) AS total,
                       SUM(CASE WHEN due_at <= ? AND state <> 'suspended' THEN 1 ELSE 0 END) AS due,
                       SUM(CASE WHEN state = 'new' THEN 1 ELSE 0 END) AS new_count,
                       SUM(CASE WHEN state = 'lapsed' THEN 1 ELSE 0 END) AS lapsed,
                       SUM(CASE WHEN state = 'mastered' THEN 1 ELSE 0 END) AS mastered,
                       SUM(review_count) AS reviews,
                       SUM(correct_count) AS correct
                  FROM mistake WHERE archived = 0{subj_clause}""",
            [ts] + sp,
        ).fetchone()

        by_subject = [dict(r) for r in conn.execute(
            f"""SELECT subject,
                       COUNT(*)                                              AS total,
                       SUM(CASE WHEN due_at <= ?
                                 AND state <> 'suspended' THEN 1 ELSE 0 END) AS due,
                       SUM(CASE WHEN state = 'new'      THEN 1 ELSE 0 END)   AS new_count,
                       SUM(CASE WHEN state = 'learning' THEN 1 ELSE 0 END)   AS learning,
                       SUM(CASE WHEN state IN ('review','mastered') THEN 1 ELSE 0 END) AS reviewing,
                       SUM(CASE WHEN state = 'lapsed'   THEN 1 ELSE 0 END)   AS lapsed,
                       SUM(lapses)                                           AS total_lapses,
                       ROUND(AVG(ease), 3)                                    AS avg_ease,
                       SUM(correct_count)                                    AS correct,
                       SUM(review_count)                                     AS reviews
                  FROM mistake WHERE archived = 0{subj_clause}
                 GROUP BY subject ORDER BY total DESC""",
            [ts] + sp,
        ).fetchall()]

        by_state = [
            dict(r) for r in conn.execute(
                f"""SELECT state, COUNT(*) AS n FROM mistake
                     WHERE archived = 0{subj_clause} GROUP BY state ORDER BY n DESC, state ASC""",
                sp,
            ).fetchall()
        ]

        by_reason = [
            dict(r) for r in conn.execute(
                f"""SELECT COALESCE(error_reason,'unknown') AS error_reason, COUNT(*) AS n
                      FROM mistake WHERE archived = 0{subj_clause}
                     GROUP BY COALESCE(error_reason,'unknown') ORDER BY n DESC, error_reason ASC""",
                sp,
            ).fetchall()
        ]
        for r in by_reason:
            r["label"] = ERROR_REASONS.get(r["error_reason"], r["error_reason"])

        top_tags = [
            dict(r) for r in conn.execute(
                f"""SELECT t.name AS tag, COUNT(*) AS n
                      FROM mistake_tag mt
                      JOIN tag t ON t.id = mt.tag_id
                      JOIN mistake m ON m.id = mt.mistake_id
                     WHERE m.archived = 0{' AND m.subject = ?' if subject else ''}
                     GROUP BY t.name ORDER BY n DESC LIMIT 15""",
                sp,
            ).fetchall()
        ]

        weak_topics = [
            dict(r) for r in conn.execute(
                f"""SELECT COALESCE(topic,'(未标注)') AS topic, COUNT(*) AS n,
                           SUM(lapses) AS lapses
                      FROM mistake WHERE archived = 0{subj_clause}
                     GROUP BY COALESCE(topic,'(未标注)')
                     ORDER BY lapses DESC, n DESC LIMIT 10""",
                sp,
            ).fetchall()
        ]

        week = conn.execute(
            f"""SELECT COUNT(*) AS reviews,
                       SUM(CASE WHEN r.rating >= 2 THEN 1 ELSE 0 END) AS correct
                  FROM review_log r JOIN mistake m ON m.id = r.mistake_id
                 WHERE r.reviewed_at >= ? AND m.archived = 0
                       {' AND m.subject = ?' if subject else ''}""",
            [ts - 7 * int(DAY)] + sp,
        ).fetchone()

    total = overview["total"] or 0
    reviews = overview["reviews"] or 0
    return {
        "subject": subject or "all",
        "total": total,
        "due_now": overview["due"] or 0,
        "new": overview["new_count"] or 0,
        "lapsed": overview["lapsed"] or 0,
        "mastered": overview["mastered"] or 0,
        "review_count": reviews,
        "accuracy": round((overview["correct"] or 0) / reviews, 4) if reviews else None,
        "last_7d": {
            "reviews": week["reviews"] or 0,
            "accuracy": round((week["correct"] or 0) / week["reviews"], 4) if week["reviews"] else None,
        },
        "by_subject": by_subject,
        "by_state": by_state,
        "by_error_reason": by_reason,
        "top_tags": top_tags,
        "weak_topics": weak_topics,
        "practice_30d": get_practice_stats(30, subject=subject, db=db),
    }


def list_tags(db: str | Path | None = None) -> list[dict[str, Any]]:
    with session(db) as conn:
        rows = conn.execute(
            """SELECT t.name AS tag, COUNT(mt.mistake_id) AS n
                 FROM tag t LEFT JOIN mistake_tag mt ON mt.tag_id = t.id
                GROUP BY t.id ORDER BY n DESC, t.name ASC"""
        ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# 导入 / 导出
# --------------------------------------------------------------------------

#: 默认快照目录（相对数据库所在目录）
ARCHIVE_DIRNAME = "archive"


def export_json(
    path: str | Path,
    *,
    subject: str | None = None,
    include_archived: bool = True,
    db: str | Path | None = None,
) -> int:
    """把题库导出成可读 JSON。``subject`` 只导某一科，适合分享/交接。

    返回导出的题数。JSON 里带 ``schema_version`` 和 ``filter``，
    以后结构变了也能看出这份文件是哪个版本、什么条件导的。
    """
    where: list[str] = []
    params: list[Any] = []
    if subject:
        where.append("subject = ?")
        params.append(subject.strip())
    if not include_archived:
        where.append("archived = 0")
    sql = "SELECT * FROM mistake"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id"

    with session(db) as conn:
        rows = conn.execute(sql, params).fetchall()
        ids = [r["id"] for r in rows]
        tagmap = _tags_for(conn, ids)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "exported_at": iso(now()),
        "filter": {"subject": subject or "all", "include_archived": include_archived},
        "count": len(rows),
        "mistakes": [dict(r) | {"tags": tagmap.get(r["id"], [])} for r in rows],
    }
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload["count"]


def _unique_path(path: Path) -> Path:
    """目标已存在时追加 -1 / -2 …，绝不覆盖已有快照。"""
    if not path.exists() and not Path(str(path) + "-wal").exists():
        return path
    i = 1
    while True:
        cand = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not cand.exists() and not Path(str(cand) + "-wal").exists():
            return cand
        i += 1


def backup_db(
    dest: str | Path | None = None,
    *,
    keep: int = 0,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """做一份整库快照。

    用 SQLite 的在线备份 API（``Connection.backup``）而不是复制文件：
    WAL 模式下 ``.db`` 之外还有 ``-wal``/``-shm``，直接 copy 可能拿到
    半写状态。backup API 会拿到一个一致的事务快照，且不阻塞写。

    ``dest`` 默认 ``<db目录>/archive/mistakes-YYYYmmdd-HHMMSS.db``。
    ``keep`` > 0 时只保留最新的 N 份快照（含刚生成的这份）。

    快照会被压成单文件（journal_mode=DELETE），并跑一次 integrity_check。
    """
    src_path = Path(db) if db else db_path()
    if not src_path.exists():
        init_db(src_path)
    src_path = src_path.resolve()

    if dest is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = src_path.parent / ARCHIVE_DIRNAME / f"mistakes-{stamp}.db"
    else:
        target = Path(dest).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target == src_path:
        # 必须先判等再去重命名，否则 _unique_path 会把"覆盖源文件"悄悄改成另一个文件名
        raise ValueError("备份目标不能是数据库文件本身")
    target = _unique_path(target)

    src = connect(src_path)
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)  # 在线备份：一致性快照，无需停机
        # 快照压成单文件，避免还要附带 -wal/-shm
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()

    # 校验时用裸连接而不是 connect()：connect() 会强制 WAL，
    # 那样快照的 header 又变回 WAL 模式了，单文件语义就被破坏
    chk = sqlite3.connect(str(target))
    chk.row_factory = sqlite3.Row
    try:
        integrity = chk.execute("PRAGMA integrity_check").fetchone()[0]
        journal = chk.execute("PRAGMA journal_mode").fetchone()[0]
        total = chk.execute("SELECT COUNT(*) AS n FROM mistake").fetchone()["n"]
    finally:
        chk.close()

    pruned = prune_backups(target.parent, keep) if keep > 0 else []
    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "mistakes": total,
        "integrity": integrity,
        "journal_mode": journal,
        "created_at": iso(now()),
        "pruned": pruned,
    }


def prune_backups(directory: str | Path, keep: int) -> list[str]:
    """只保留 ``directory`` 下最新的 ``keep`` 份 ``mistakes-*.db``，返回被删的文件名。"""
    if keep <= 0:
        return []
    d = Path(directory)
    if not d.is_dir():
        return []
    files = [p for p in d.glob("mistakes-*.db") if p.is_file()]
    files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)

    removed: list[str] = []
    for old in files[keep:]:
        for suffix in ("", "-wal", "-shm"):
            side = Path(str(old) + suffix)
            if side.exists():
                side.unlink()
        removed.append(old.name)
    return removed


def reset(db: str | Path | None = None) -> None:
    """清空所有数据（保留表结构）。主要给测试和"重新开始"用。"""
    with session(db) as conn, transaction(conn):
        conn.execute("DELETE FROM attempt")
        conn.execute("DELETE FROM unit")
        conn.execute("DELETE FROM review_log")
        conn.execute("DELETE FROM mistake_tag")
        conn.execute("DELETE FROM tag")
        conn.execute("DELETE FROM mistake")
        conn.execute(
            "DELETE FROM sqlite_sequence "
            "WHERE name IN ('mistake','tag','review_log','unit','attempt')"
        )
