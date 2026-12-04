"""错题库（mistake bank）—— 带 SM-2 复习调度的 SQLite 错题本。

对外的两层：
    ``mistake_bank.store``      —— 单文件存储层：建表 + 增删改查 + 复习调度
                                   （纯函数，短连接，线程安全）
    ``mistake_bank.mcp_server`` —— 把 store 暴露成 MCP 工具
"""

from __future__ import annotations

from . import store
from .store import (
    DEFAULT_DB_PATH,
    SCHEMA_VERSION,
    db_path,
    init_db,
    ERROR_REASONS,
    RATINGS,
    add_mistake,
    add_mistakes_bulk,
    archive_mistake,
    backup_db,
    delete_mistake,
    end_unit,
    export_json,
    get_mistake,
    get_practice_stats,
    get_stats,
    get_unit,
    iso,
    list_due,
    list_tags,
    list_units,
    log_attempt,
    prune_backups,
    record_review,
    reset,
    review_history,
    schedule,
    search_mistakes,
    search_attempts,
    start_unit,
    update_mistake,
)

__version__ = "0.2.0"

__all__ = [
    "DEFAULT_DB_PATH",
    "ERROR_REASONS",
    "RATINGS",
    "SCHEMA_VERSION",
    "add_mistake",
    "add_mistakes_bulk",
    "archive_mistake",
    "backup_db",
    "db_path",
    "delete_mistake",
    "end_unit",
    "export_json",
    "get_mistake",
    "get_practice_stats",
    "get_stats",
    "get_unit",
    "init_db",
    "iso",
    "list_due",
    "list_tags",
    "list_units",
    "log_attempt",
    "prune_backups",
    "record_review",
    "reset",
    "review_history",
    "schedule",
    "search_mistakes",
    "search_attempts",
    "start_unit",
    "store",
    "update_mistake",
    "__version__",
]
