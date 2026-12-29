"""LLM 错误类型。

- ``LlmError``：携带结构化 ``LlmFailure``
- ``SnapshotError``：确定性不变式破坏（如 ``INVALID_PREPARED_CALL``）
"""

from __future__ import annotations

from typing import Any

from .types import LlmFailure


class LlmError(Exception):
    def __init__(self, failure: LlmFailure, *, message: str | None = None) -> None:
        """构造 LLM 错误（携带结构化 failure）。"""
        super().__init__(message or failure.code)
        self.failure = failure


class SnapshotError(Exception):
    """确定性的状态/不变式破坏（对应 dsh 的 SnapshotError，如 INVALID_PREPARED_CALL）。"""

    def __init__(self, code: str, message: str) -> None:
        """构造确定性不变式破坏错误（带 code）。"""
        super().__init__(f"{code}: {message}")
        self.code = code
