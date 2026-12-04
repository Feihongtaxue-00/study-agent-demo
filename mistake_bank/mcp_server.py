"""MCP 服务端：把错题库的 API 暴露给任意支持 MCP 的 Agent。

双后端设计
----------
工具只定义一次（本文件里的 ``@tool`` 函数），然后：

* 能 import 到官方 ``mcp`` SDK  → 用 FastMCP，schema 由 SDK 从类型标注生成；
* import 不到（Python 版本/依赖冲突） → 用本文件内置的零依赖 stdio
  JSON-RPC 实现，schema 由 ``_introspect()`` 从同一批函数现推。

所以"依赖装不上"不会导致服务不可用，两种模式下工具名/描述/入参完全一致。

启动：
    python -m mistake_bank.mcp_server                # stdio（给 MCP 客户端挂载）
    python -m mistake_bank.mcp_server --backend raw  # 强制用内置实现
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import logging
import sys
import types
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__, analysis, lesson, store
from .stdio import configure_utf8_stdio

log = logging.getLogger("mistake_bank.mcp")

# --------------------------------------------------------------------------
# 工具注册表
# --------------------------------------------------------------------------


@dataclass
class Tool:
    name: str
    fn: Callable[..., Any]
    description: str
    schema: dict[str, Any] = field(default_factory=dict)


REGISTRY: dict[str, Tool] = {}


def tool(name: str | None = None, description: str | None = None):
    """把函数登记为一个 MCP 工具（装饰器本身不做任何包装）。"""

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        tname = name or fn.__name__
        desc = description or _summarize(fn.__doc__)
        REGISTRY[tname] = Tool(tname, fn, desc, _introspect(fn))
        return fn

    return deco


# --------------------------------------------------------------------------
# 从函数签名推导 JSON Schema（raw 后端用）
# --------------------------------------------------------------------------


def _summarize(doc: str | None) -> str:
    """取 docstring 里参数说明之前的部分作为工具描述。"""
    if not doc:
        return ""
    lines: list[str] = []
    for line in doc.strip().splitlines():
        stripped = line.strip()
        if not stripped:
            if lines:
                break
            continue
        if _PARAM_LINE.match(stripped):
            break
        lines.append(stripped)
    return " ".join(lines)


# 只把 ASCII 标识符开头的 "name: 说明" 当成参数行。
# 不能直接用 \w —— Python 的 \w 匹配中文，"学情快照：总量…" 会被误判成参数行。
_PARAM_LINE = __import__("re").compile(r"^([A-Za-z_]\w*)\s*[:：]\s*\S")


def _param_doc(doc: str | None, pname: str) -> str | None:
    if not doc:
        return None
    pattern = __import__("re").compile(rf"^\s*{pname}\s*[:：]\s*(.+)$", __import__("re").MULTILINE)
    m = pattern.search(doc)
    return m.group(1).strip() if m else None


def _type_schema(tp: Any) -> dict[str, Any]:
    if tp is inspect.Parameter.empty or tp in (str, Any):
        return {"type": "string"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is dict or tp is getattr(typing, "Dict", dict):
        return {"type": "object"}

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)

    if origin in (list, typing.List):
        return {"type": "array", "items": _type_schema(args[0]) if args else {}}
    if origin in (dict, typing.Dict):
        return {"type": "object"}
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            base = _type_schema(non_none[0])
            base["nullable"] = True
            return base
        return {"anyOf": [_type_schema(a) for a in non_none]}
    return {"type": "string"}


def _introspect(fn: Callable[..., Any]) -> dict[str, Any]:
    try:
        hints = typing.get_type_hints(fn)
    except Exception:  # 前向引用解析失败时退回裸签名
        hints = {}
    sig = inspect.signature(fn)
    props: dict[str, Any] = {}
    required: list[str] = []
    for pname, param in sig.parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        prop = _type_schema(hints.get(pname, param.annotation))
        if param.default is not inspect.Parameter.empty:
            prop["default"] = param.default
            if isinstance(param.default, bool):
                prop["type"] = "boolean"
        else:
            required.append(pname)
        doc = _param_doc(fn.__doc__, pname)
        if doc:
            prop["description"] = doc
        props[pname] = prop
    return {"type": "object", "properties": props, "required": required}


# --------------------------------------------------------------------------
# 工具定义
# --------------------------------------------------------------------------


@tool()
def add_mistake(
    question: str,
    answer: str = "",
    subject: str = "general",
    topic: str | None = None,
    my_answer: str | None = None,
    error_reason: str | None = None,
    notes: str | None = None,
    source: str | None = None,
    difficulty: int = 3,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """记录一道新错题。返回入库后的完整记录（含 id 和下次复习时间）。

    question: 题干/原题，必填
    answer: 正确答案或解析
    subject: 学科，如 maths / english / c
    topic: 知识点，如 导数 / 指针 / 时态
    my_answer: 当时写错的答案，方便日后对比
    error_reason: 错因，可选 concept(概念不清) careless(粗心) calculation(算错) reading(审题) method(方法) time(超时) unknown；也接受中文
    notes: 自由备注/心得
    source: 来源，如 "2023 期中卷第 12 题"
    difficulty: 难度 1-5，默认 3
    tags: 标签列表，如 ["求导","复合函数"]
    """
    return store.add_mistake(
        question,
        answer=answer,
        subject=subject,
        topic=topic,
        my_answer=my_answer,
        error_reason=error_reason,
        notes=notes,
        source=source,
        difficulty=difficulty,
        tags=tags,
    )


@tool()
def add_mistakes(items: list[dict[str, Any]]) -> dict[str, Any]:
    """批量录入错题（一次事务，任一条失败则全部回滚）。

    items: 字典列表，每个字典的字段与 add_mistake 的参数同名（question 必填）
    """
    created = store.add_mistakes_bulk(items)
    return {"count": len(created), "ids": [c["id"] for c in created], "items": created}


@tool()
def get_mistake(mistake_id: int) -> dict[str, Any]:
    """按 id 取一道错题的完整内容。

    mistake_id: 错题 id
    """
    row = store.get_mistake(mistake_id)
    if row is None:
        raise LookupError(f"错题 {mistake_id} 不存在")
    row["review_history"] = store.review_history(mistake_id, limit=10)
    return row


@tool()
def search_mistakes(
    query: str | None = None,
    subject: str | None = None,
    tags: list[str] | None = None,
    state: str | None = None,
    error_reason: str | None = None,
    topic: str | None = None,
    difficulty_min: int | None = None,
    difficulty_max: int | None = None,
    due_only: bool = False,
    include_archived: bool = False,
    limit: int = 20,
    offset: int = 0,
    order_by: str = "auto",
) -> dict[str, Any]:
    """按条件检索错题，返回 {total, count, items}。所有条件可组合。

    query: 关键词，在题干/解析/知识点/备注/错因中做子串匹配（中文安全）
    subject: 限制学科
    tags: 标签列表，要求同时具备这些标签
    state: new/learning/review/lapsed/mastered/suspended
    error_reason: 错因过滤
    topic: 知识点关键字（子串）
    difficulty_min: 难度下限 1-5
    difficulty_max: 难度上限 1-5
    due_only: 只返回当前已到期的
    include_archived: 是否包含已归档
    limit: 返回条数，默认 20，上限 200
    offset: 分页偏移
    order_by: 排序 auto(相关度) / due(最急) / created(最新) / difficulty / lapses(错最多)
    """
    return store.search_mistakes(
        query,
        subject=subject,
        tags=tags,
        state=state,
        error_reason=error_reason,
        topic=topic,
        difficulty_min=difficulty_min,
        difficulty_max=difficulty_max,
        include_archived=include_archived,
        due_only=due_only,
        limit=limit,
        offset=offset,
        order_by=order_by,
    )


@tool()
def update_mistake(
    mistake_id: int,
    question: str | None = None,
    answer: str | None = None,
    subject: str | None = None,
    topic: str | None = None,
    my_answer: str | None = None,
    error_reason: str | None = None,
    notes: str | None = None,
    source: str | None = None,
    difficulty: int | None = None,
    tags: list[str] | None = None,
    state: str | None = None,
) -> dict[str, Any]:
    """局部修改错题（只改传入的字段，其它保持不变）。

    mistake_id: 错题 id
    question: 新题干
    answer: 新答案
    subject: 新学科
    topic: 新知识点
    my_answer: 新错误答案
    error_reason: 新错因
    notes: 新备注
    source: 新来源
    difficulty: 新难度 1-5
    tags: 新标签列表，会整体替换（传 [] 表示清空）
    state: 新状态
    """
    fields: dict[str, Any] = {}
    for key, value in {
        "question": question, "answer": answer, "subject": subject,
        "topic": topic, "my_answer": my_answer, "error_reason": error_reason,
        "notes": notes, "source": source, "difficulty": difficulty, "state": state,
    }.items():
        if value is not None:
            fields[key] = value
    if not fields and tags is None:
        raise ValueError("没有传入任何要修改的字段")
    return store.update_mistake(mistake_id, tags=tags, **fields)


@tool()
def list_due(
    limit: int = 20,
    subject: str | None = None,
    tags: list[str] | None = None,
    include_new: bool = True,
) -> dict[str, Any]:
    """取"现在该复习"的错题队列，按到期时间从早到晚排序。

    limit: 最多返回多少条，默认 20
    subject: 只取某个学科
    tags: 只取带这些标签的
    include_new: 是否包含从未复习过的新题（默认包含）
    """
    return store.list_due(limit, subject=subject, tags=tags, include_new=include_new)


@tool()
def record_review(
    mistake_id: int,
    rating: int,
    note: str | None = None,
    duration_ms: int | None = None,
    unit_id: int | None = None,
    correct: bool = True,
    hint_level: int = 0,
    guessed: bool = False,
    first_try: bool | None = None,
    can_explain: bool | None = None,
) -> dict[str, Any]:
    """记录一次复习结果，并自动算出下次复习时间（SM-2 变体）。

    mistake_id: 错题 id
    rating: 0=忘了 1=勉强 2=正常 3=轻松。答对但很吃力用 1，秒答用 3
    note: 本次复盘备注（如 "又忘了链式法则"）
    duration_ms: 作答耗时（毫秒），可选，用于分析是否超时
    unit_id: 若在课堂单元里复习，传单元 id；会同时写一条 attempt，参与周复盘
    correct: 本次是否答对（仅 unit_id 模式使用）
    hint_level: 提示级别 0..3（仅 unit_id 模式使用）
    guessed: 是否猜对（仅 unit_id 模式使用）
    first_try: 是否第一次就答对（仅 unit_id 模式使用）
    can_explain: 能否说清理由（仅 unit_id 模式使用）
    """
    if unit_id is not None:
        return lesson.review(
            unit_id, mistake_id, rating,
            correct=correct,
            hint_level=hint_level,
            guessed=guessed,
            first_try=first_try,
            can_explain=can_explain,
            note=note,
            duration_ms=duration_ms,
            db=store.db_path(),
        )
    return store.record_review(mistake_id, rating, note=note, duration_ms=duration_ms)


@tool()
def get_stats(subject: str | None = None) -> dict[str, Any]:
    """学情快照：总量、今日到期数、分学科、状态分布、错因分布、薄弱知识点、近 7 天正确率。

    subject: 只看某个学科，不传则看全部
    """
    return store.get_stats(subject)


@tool()
def get_analysis(days: int = 30, top: int = 5) -> dict[str, Any]:
    """错题数据分析：正确率、错因分布、遗忘曲线、薄弱考点、卡死题、候选行动项。

    数字由代码算出，不写文件。用于"看看我最近错在哪、该怎么调整"。

    days: 统计窗口（天），默认 30
    top: 薄弱考点 / 卡死题各返回几条，默认 5，上限 20
    """
    data = analysis.gather(days)
    act = analysis.actions(data)
    return analysis.condense(data, act, top)


@tool()
def list_tags() -> list[dict[str, Any]]:
    """列出全部标签及每个标签下的错题数量（按数量降序）。"""
    return store.list_tags()


@tool()
def archive_mistake(mistake_id: int, archived: bool = True) -> dict[str, Any]:
    """归档或取消归档一道错题。归档后不出现在到期队列，但数据保留。

    mistake_id: 错题 id
    archived: True 归档，False 取消归档
    """
    ok = store.archive_mistake(mistake_id, archived)
    if not ok:
        raise LookupError(f"错题 {mistake_id} 不存在")
    return {"id": mistake_id, "archived": archived}


@tool()
def delete_mistake(mistake_id: int) -> dict[str, Any]:
    """物理删除一道错题及其复习历史。不可恢复，优先考虑 archive_mistake。

    mistake_id: 错题 id
    """
    ok = store.delete_mistake(mistake_id)
    if not ok:
        raise LookupError(f"错题 {mistake_id} 不存在")
    return {"id": mistake_id, "deleted": True}


@tool()
def review_history(mistake_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """查看某道错题的复习流水（评分、间隔变化、时间）。

    mistake_id: 错题 id
    limit: 返回最近多少条
    """
    return store.review_history(mistake_id, limit)


@tool()
def start_unit(subject: str, target: str, planned_min: int = 20,
               allow_open: bool = False) -> dict[str, Any]:
    """开一个学习单元（20 分钟起步，按时长升级规则逐步加长）。

    和 lesson.start 使用同一套约束：默认拒绝在已有未结束单元时另开，
    并同时创建课堂检查点，后续可以用 lesson_checkpoint / end_unit 续接。

    target 必须是"这一单元只解决的那一个点"，一句话说不清就说明靶子还没定。

    subject: 科目，maths / c
    target: 本单元靶点，一句话
    planned_min: 计划时长（分钟），默认 20
    allow_open: 用户明确要求另开时才设为 True
    """
    return lesson.start(subject, target, planned_min=planned_min,
                        allow_open=allow_open, db=store.db_path())


@tool()
def log_attempt(
    question: str,
    unit_id: int | None = None,
    subject: str | None = None,
    topic: str | None = None,
    correct: bool = True,
    hint_level: int = 0,
    guessed: bool = False,
    first_try: bool | None = None,
    can_explain: bool | None = None,
    error_reason: str | None = None,
    duration_ms: int | None = None,
) -> dict[str, Any]:
    """记录一道题的作答（对的错的都记）。周复盘的"独立完成率/首次正确率"靠它。

    independent 是派生字段：只有"答对 + 没用提示 + 不是猜的"才算独立完成。
    猜对不算独立完成，且必须进错题库（返回里 suggest_mistake=True）。

    question: 题干，必填
    unit_id: 所属单元 id，可不填
    subject: 学科，不填则继承单元
    topic: 知识点，写 "定积分-变上限" 这种；知识网络的边写 "网络-值传递↔指针"
    correct: 是否答对，默认 True
    hint_level: 提示级别 0 无提示 / 1 指方向 / 2 关键一步 / 3 完整示范
    guessed: 是否猜对的（猜对不算独立完成）
    first_try: 是否第一次就答对
    can_explain: 能否说清理由（"会讲"的唯一判据）
    error_reason: 错因 concept/method/calculation/careless/reading
    duration_ms: 作答耗时（毫秒）
    """
    return store.log_attempt(
        question,
        unit_id=unit_id,
        subject=subject,
        topic=topic,
        correct=correct,
        hint_level=hint_level,
        guessed=guessed,
        first_try=first_try,
        can_explain=can_explain,
        error_reason=error_reason,
        duration_ms=duration_ms,
    )


@tool()
def end_unit(
    unit_id: int,
    actual_min: float | None = None,
    interrupts: int | None = None,
    recall: int | None = None,
    story: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """结束一个单元，补时长 / 中断次数 / 事后复述质量，并写日志、备份。

    它是 lesson.finish 的简写：会读取已有检查点的 progress/next_step；
    没有检查点时使用占位说明，仍会生成可追溯的收尾记录。

    unit_id: 单元 id
    actual_min: 实际时长（分钟），不传记为未知，不按墙钟估算
    interrupts: 中断次数（Agent 判定，见「时长升级规则」）
    recall: 事后复述 0 讲不出 / 1 勉强 / 2 正常 / 3 很顺
    story: 用过的故事编号（stories.md），用于一个月内不重复
    notes: 备注
    """
    checkpoint = lesson.get_checkpoint(unit_id, db=store.db_path()) or {}
    progress = checkpoint.get("progress") or "由 end_unit 结束；未记录进度"
    next_step = checkpoint.get("next_step") or "下次开始前重新确认"
    return lesson.finish(
        unit_id,
        progress=progress,
        next_step=next_step,
        blocker=checkpoint.get("blocker"),
        network=checkpoint.get("network"),
        homework=checkpoint.get("homework"),
        plan_item=checkpoint.get("plan_item"),
        completed=False,
        actual_min=actual_min,
        interrupts=interrupts,
        recall=recall,
        story=story,
        notes=notes,
        db=store.db_path(),
    )


@tool()
def lesson_status(subject: str | None = None) -> dict[str, Any]:
    """读取课程入口状态：未结束单元、最近完成单元、待同步、到期题和周计划。

    subject: 只看某个科目，不传则看全部
    """
    return lesson.status(subject=subject, db=store.db_path())


@tool()
def lesson_checkpoint(
    unit_id: int,
    progress: str | None = None,
    blocker: str | None = None,
    next_step: str | None = None,
    network: str | None = None,
    homework: str | None = None,
    plan_item: str | None = None,
    last_answer: str | None = None,
    last_feedback: str | None = None,
) -> dict[str, Any]:
    """保存课堂中的进度摘要、卡点和下一问；至少提供一项。

    unit_id: 单元 id
    progress: 实际学到哪里
    blocker: 实际卡点或未知
    next_step: 下一问/下一步
    network: 知识网络边的状态
    homework: 后续练习
    plan_item: 周计划编号，如 H1
    last_answer: 用户回答的简要原话
    last_feedback: 已确认的反馈
    """
    return lesson.checkpoint(
        unit_id,
        progress=progress,
        blocker=blocker,
        next_step=next_step,
        network=network,
        homework=homework,
        plan_item=plan_item,
        last_answer=last_answer,
        last_feedback=last_feedback,
        db=store.db_path(),
    )


@tool()
def lesson_finish(
    unit_id: int,
    progress: str,
    next_step: str,
    blocker: str | None = None,
    network: str | None = None,
    homework: str | None = None,
    plan_item: str | None = None,
    completed: bool = False,
    actual_min: float | None = None,
    interrupts: int | None = None,
    recall: int | None = None,
    story: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """完整收尾单元：保存进度、下一步、周计划、日志和数据库快照。

    unit_id: 单元 id
    progress: 做到哪里和结果，必填
    next_step: 下次第一问或下一步，必填
    blocker: 卡点或未知
    network: 知识网络边的状态
    homework: 后续练习
    plan_item: 周计划编号，完成时才勾选
    completed: 是否确实完成目标
    actual_min: 有效学习分钟数；未知请省略
    interrupts: 中断次数；未知请省略
    recall: 事后复述 0..3
    story: 用过的故事编号，如 3
    notes: 单元备注
    """
    return lesson.finish(
        unit_id,
        progress=progress,
        next_step=next_step,
        blocker=blocker,
        network=network,
        homework=homework,
        plan_item=plan_item,
        completed=completed,
        actual_min=actual_min,
        interrupts=interrupts,
        recall=recall,
        story=story,
        notes=notes,
        db=store.db_path(),
    )


@tool()
def lesson_sync(unit_id: int) -> dict[str, Any]:
    """为已结束单元重试日志、周计划和数据库快照。"""
    return lesson.sync(unit_id, db=store.db_path())


@tool()
def search_attempts(
    query: str | None = None,
    subject: str | None = None,
    topic: str | None = None,
    correct: bool | None = None,
    independent: bool | None = None,
    days: int = 30,
    limit: int = 20,
) -> dict[str, Any]:
    """检索作答流水（每道题的作答记录），按时间倒序。

    topic 写 "网络-A↔B" 就能查某条知识边最近有没有问过。

    query: 题干/知识点关键词
    subject: 学科
    topic: 知识点子串，如 "网络-值传递↔指针"
    correct: 只看答对 / 答错
    independent: 只看独立完成 / 非独立
    days: 回看天数，默认 30
    limit: 最多返回多少条
    """
    return store.search_attempts(
        query, subject=subject, topic=topic, correct=correct,
        independent=independent, days=days, limit=limit,
    )


@tool()
def get_practice_stats(days: int = 30, subject: str | None = None) -> dict[str, Any]:
    """周复盘三指标：独立完成率 / 首次正确率 / 复习准时率，加单元数、时长、中断、复述。

    days: 统计窗口（天），默认 30；周复盘用 7
    subject: 只看某个科目
    """
    return store.get_practice_stats(days, subject=subject)


@tool()
def list_units(days: int = 14, subject: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """最近的单元列表（新→旧），每个带做题数、独立率、中断次数、复述质量。

    days: 回看天数，默认 14
    subject: 只看某个科目
    limit: 最多返回多少条
    """
    return store.list_units(days, subject=subject, limit=limit)


# --------------------------------------------------------------------------
# 后端一：官方 MCP SDK（FastMCP）
# --------------------------------------------------------------------------


def _load_server_class() -> tuple[Any, str] | None:
    """找到官方 SDK 的 server 类，兼容 mcp 1.x / 2.x。

    mcp 2.0 把 ``FastMCP`` 重命名为 ``MCPServer``（模块也从
    ``mcp.server.fastmcp`` 挪到 ``mcp.server.mcpserver``）。两者的
    ``add_tool(fn, name=, description=)`` 和 ``run(transport="stdio")``
    签名一致，所以注册逻辑可以共用。
    """
    candidates = (
        ("mcp.server.mcpserver", "MCPServer"),   # mcp >= 2.0
        ("mcp.server", "MCPServer"),
        ("mcp.server.fastmcp", "FastMCP"),       # mcp 1.x
        ("mcp.server", "FastMCP"),
        ("fastmcp", "FastMCP"),                  # 独立发行版
    )
    for module_name, attr in candidates:
        try:
            mod = importlib.import_module(module_name)
        except Exception:
            continue
        cls = getattr(mod, attr, None)
        if isinstance(cls, type):
            label = f"{module_name}.{attr}"
            log.info("检测到 MCP SDK: %s", label)
            return cls, label
    return None


def _tool_error_cls() -> Any | None:
    """SDK 用来把业务异常转成"可读错误文本"的异常类型（mcp 2.x）。"""
    for module_name in ("mcp.server.mcpserver.exceptions", "mcp.server.fastmcp.exceptions"):
        try:
            mod = importlib.import_module(module_name)
        except Exception:
            continue
        cls = getattr(mod, "ToolError", None)
        if isinstance(cls, type):
            return cls
    return None


def _wrap_for_sdk(fn: Callable[..., Any], error_cls: Any) -> Callable[..., Any]:
    """把任意异常包成 ``ToolError``，让客户端看到 "LookupError: 错题 9 不存在"
    而不是一句笼统的 "Error executing tool"。

    ``functools.wraps`` + 显式 ``__signature__`` 是必需的：SDK 靠
    ``inspect.signature`` 生成 inputSchema，wrapper 的 ``*args/**kwargs``
    会让 schema 退化成空对象。
    """
    import functools

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except error_cls:
            raise
        except Exception as exc:  # noqa: BLE001
            raise error_cls(f"{type(exc).__name__}: {exc}") from exc

    wrapper.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    wrapper.__annotations__ = getattr(fn, "__annotations__", {})
    return wrapper


def _register_one(server: Any, t: Tool) -> None:
    """兼容不同版本 MCP SDK 的注册 API；都不成就抛异常。"""
    fn = t.fn
    error_cls = _tool_error_cls()
    if error_cls is not None:
        fn = _wrap_for_sdk(fn, error_cls)

    if hasattr(server, "add_tool"):
        try:
            server.add_tool(fn, name=t.name, description=t.description)
            return
        except TypeError:
            try:
                server.add_tool(fn)
                return
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"add_tool 失败: {exc}") from exc
    if hasattr(server, "tool"):
        try:
            server.tool(name=t.name, description=t.description)(fn)
            return
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"tool 装饰器失败: {exc}") from exc
    raise RuntimeError("该 MCP SDK 版本没有可用的工具注册接口")


def build_sdk_server(server_cls: Any) -> Any:  # pragma: no cover - 依赖外部 SDK
    """构造 server 并注册全部工具；任何一个失败都抛异常（由 main 回退）。"""
    try:
        server = server_cls("mistake-bank", version=__version__)
    except TypeError:
        server = server_cls("mistake-bank")
    for t in REGISTRY.values():
        _register_one(server, t)
    log.info("SDK 后端已注册 %d 个工具", len(REGISTRY))
    return server


# --------------------------------------------------------------------------
# 后端二：零依赖 stdio JSON-RPC（MCP 规范子集）
# --------------------------------------------------------------------------

PROTOCOL_VERSION = "2024-11-05"


class RawServer:
    """够用的 MCP 实现：initialize / tools.list / tools.call / ping。"""

    def __init__(self, name: str = "mistake-bank", version: str = "0.1.0") -> None:
        self.name = name
        self.version = version

    # -- 基础收发 ---------------------------------------------------------
    def _send(self, payload: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def _reply(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _error(self, req_id: Any, code: int, message: str, data: Any = None) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self._send({"jsonrpc": "2.0", "id": req_id, "error": err})

    # -- 方法 -------------------------------------------------------------
    def serve_forever(self) -> None:
        log.info("raw stdio 后端启动，工具数 %d", len(REGISTRY))
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                self._error(None, -32700, f"JSON 解析失败: {exc}")
                continue
            if isinstance(msg, list):  # 兼容批量请求
                for item in msg:
                    self._handle(item)
            else:
                self._handle(msg)

    def _handle(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        is_notification = "id" not in msg

        if method == "initialize":
            self._reply(req_id, {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            })
        elif method in ("notifications/initialized", "initialized"):
            return  # 通知无需响应
        elif method == "ping":
            self._reply(req_id, {})
        elif method == "tools/list":
            self._reply(req_id, {"tools": [
                {"name": t.name, "description": t.description, "inputSchema": t.schema}
                for t in REGISTRY.values()
            ]})
        elif method == "tools/call":
            self._call_tool(req_id, params)
        elif method == "resources/list":
            self._reply(req_id, {"resources": []})
        elif method == "prompts/list":
            self._reply(req_id, {"prompts": []})
        elif is_notification:
            return
        else:
            self._error(req_id, -32601, f"不支持的方法: {method}")

    def _call_tool(self, req_id: Any, params: dict[str, Any]) -> None:
        name = params.get("name")
        args = params.get("arguments") or {}
        tool_def = REGISTRY.get(name)
        if tool_def is None:
            self._error(req_id, -32602, f"未知工具: {name}")
            return
        try:
            result = tool_def.fn(**args)
        except TypeError as exc:
            self._reply(req_id, {
                "content": [{"type": "text", "text": f"参数错误: {exc}"}],
                "isError": True,
            })
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("工具 %s 执行失败", name)
            self._reply(req_id, {
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                "isError": True,
            })
            return

        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        self._reply(req_id, {"content": [{"type": "text", "text": text}], "isError": False})


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="mistake-bank-mcp", description="错题库 MCP 服务")
    parser.add_argument("--db", help="数据库文件路径（默认 data/mistakes.db）", default=None)
    parser.add_argument(
        "--backend", choices=["auto", "sdk", "raw", "fastmcp"], default="auto",
        help="auto=有官方 SDK 就用；sdk=强制 SDK；raw=零依赖内置实现（fastmcp 是 sdk 的旧别名）",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    backend = "sdk" if args.backend == "fastmcp" else args.backend

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        stream=sys.stderr,  # 关键：stdout 只留给协议消息
        format="%(levelname)s %(name)s: %(message)s",
    )

    if args.db:
        import os

        os.environ["MISTAKE_DB"] = str(Path(args.db).expanduser().resolve())

    path = store.init_db()
    log.info("数据库: %s", path)
    log.info("当前错题数: %s", store.get_stats()["total"])

    if backend in ("auto", "sdk"):
        found = _load_server_class()
        server = None
        if found is not None:
            server_cls, label = found
            try:
                server = build_sdk_server(server_cls)
            except Exception as exc:  # noqa: BLE001
                # 宁可整体回退，也不要留下"工具只注册了一半"的服务
                log.warning("SDK 后端(%s)初始化失败(%s)，回退到内置 stdio 实现", label, exc)
        if server is not None:
            server.run()
            return 0
        if backend == "sdk":
            log.error("无法启用 SDK 后端（mcp 未安装或工具注册失败）")
            return 2
        log.warning("未使用官方 MCP SDK，采用内置 stdio 实现")

    RawServer().serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
