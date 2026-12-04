"""Windows 控制台/管道默认使用 GBK，会把交互入口直接弄崩。

MCP 规范和本项目的 JSON 输出都按 UTF-8 处理；在 ``main`` 开头把标准流
重新配置成 UTF-8，避免 ``⚠``、``↔`` 这类字符在 cp936 下抛
``UnicodeEncodeError``，也避免 MCP 客户端收到 GBK 字节而不是 UTF-8。
"""

from __future__ import annotations

import sys


def configure_utf8_stdio() -> None:
    """把可重配的标准流切到 UTF-8；不支持的流（如测试里的 StringIO）跳过。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            # 某些被重定向的流不允许重配；保持原样，交给调用方处理。
            pass
