"""会话错误类型（三种必须区分）。

对应 dsh: packages/session/session-format 的错误分类。
"""

from __future__ import annotations


class SessionFormatError(Exception):
    """格式不可读：遇到不认识的类型且没有 ignorable 标记等。"""


class SessionLockedError(Exception):
    """并发写：会话文件已被另一个写者持有。"""


class SessionCorruptedError(Exception):
    """能读但有损坏（校验失败等）。"""


class SessionNotFoundError(Exception):
    """会话不存在。"""
