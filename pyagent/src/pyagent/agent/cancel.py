"""CancelToken —— 协作式取消。

对应 dsh: AbortController / AbortSignal 的语义（协作式取消）。

**为什么自写 CancelToken 而不是用 asyncio.Task.cancel()**：
``Task.cancel()`` 的取消不可控（会打断任意 await 点），且 ``CancelledError``
继承 BaseException，不能用普通 ``except Exception`` 捕获 → 重试/finally 逻辑
容易写错。自写 token 让取消是**协作式**的：检查点由我们显式放置。
"""

from __future__ import annotations

import asyncio
from typing import Any

# AbortCause: {"kind": "user" | "parent" | "hook" | "disposed" | "interrupted"}
_ABORT_KINDS = frozenset({"user", "parent", "hook", "disposed", "interrupted"})


class Cancelled(Exception):
    """取消信号（对应 asyncio.CancelledError / dsh 的 abort）。"""

    def __init__(self, cause: Any = None) -> None:
        """构造取消异常，保留触发它的 cause。"""
        super().__init__("cancelled")
        self.cause = cause


def is_abort_cause(value: Any) -> bool:
    """判断是否为一个规范的 AbortCause。"""
    if isinstance(value, dict):
        return "kind" in value and value.get("kind") in _ABORT_KINDS
    return False


class CancelToken:
    """协作式取消令牌（对应 dsh CancelToken / AbortSignal）。

    - ``cancel(reason)``：首个 cause 胜出（后续调用忽略）
    - ``is_cancelled``：布尔
    - ``reason``：未取消时为 None
    - ``throw_if_aborted()``：已取消则抛 ``Cancelled``
    - ``wait()``：返回一个在取消时完成的 awaitable
    """

    def __init__(self) -> None:
        """创建一个未取消的令牌。"""
        self._cancelled = False
        self._reason: Any = None
        self._waiters: list[asyncio.Future] = []

    def cancel(self, reason: Any = None) -> None:
        """取消；首个 cause 胜出。"""
        if self._cancelled:
            return
        self._cancelled = True
        self._reason = reason
        for f in self._waiters:
            if not f.done():
                f.set_result(None)
        self._waiters.clear()

    @property
    def is_cancelled(self) -> bool:
        """是否已取消。"""
        return self._cancelled

    @property
    def reason(self) -> Any:
        """取消原因（未取消时为 None）。"""
        return self._reason if self._cancelled else None

    def throw_if_aborted(self) -> None:
        """若已取消则抛出 Cancelled（协作式取消检查点）。"""
        if self._cancelled:
            raise Cancelled(self._reason)

    async def wait(self) -> None:
        """等待取消；已取消则立即返回。"""
        if self._cancelled:
            return
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        try:
            await fut
        finally:
            if fut in self._waiters:
                self._waiters.remove(fut)

    def __repr__(self) -> str:
        """调试表示：显示是否已取消。"""
        return f"<CancelToken cancelled={self._cancelled}>"


def aborted_cancel_cause(token: CancelToken) -> dict[str, Any] | None:
    """把 token.reason 归一化成 AbortCause（进日志前必须归一化）。

    归一化原因：外部库会往 reason 上挂 Exception 对象，直接序列化会让日志混入
    非 JSON 内容，破坏可回放性。
    """
    reason = token.reason
    if reason is None:
        return None
    if is_abort_cause(reason):
        return reason
    return {"kind": "user"}
