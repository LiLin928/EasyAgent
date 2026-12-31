"""子代理激活执行记录与并发原语。

对应 dsh: packages/subagent/subagent/src/activation.ts。

- ``Activation``：一次 activation 的运行时记录；
- ``ActivationPool``：每棵 activation 树的活跃名额（超限 ACTIVATION_LIMIT_REACHED，不排队）；
- ``ChildLock``：同一 child_id 的投放/释放/结算串行化；
- ``final_assistant_output``：子级最终输出选择（独立模块见 assistant_output.py）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

from .types import ACTIVATION_LIMIT_REACHED, SubagentError


class ActivationPool:
    """每棵 activation 树共享的活跃名额（dsh ActivationPool）。"""

    def __init__(self) -> None:
        self._slots: set[object] = set()

    def reserve(self, capacity: int) -> Callable[[], None]:
        """占一个名额，返回幂等的释放函数；超限抛 ACTIVATION_LIMIT_REACHED。"""
        if len(self._slots) >= max(1, int(capacity)):
            raise SubagentError(
                ACTIVATION_LIMIT_REACHED,
                f"subagent limit reached (active child limit: {capacity}); "
                "wait for an existing child to finish or complete this work with the current agents",
            )
        slot = object()
        self._slots.add(slot)

        def release() -> None:
            self._slots.discard(slot)

        return release

    def size(self) -> int:
        return len(self._slots)


class ChildLock:
    """同一持久 child_id 上的操作串行化（asyncio.Lock 分桶）。"""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, child_id: str) -> asyncio.Lock:
        lock = self._locks.get(child_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[child_id] = lock
        return lock


@dataclass
class Activation:
    """一次受管理的执行记录（本地子级）。"""

    child_id: str
    run_id: str
    parent: Any
    provider: str
    delivery: str = "parent"                     # parent | caller
    result_future: Any = None                    # asyncio.Future[SubagentResult]
    release_slot: Callable[[], None] | None = None
    owned_children: set[str] = field(default_factory=set)
    output_start_seq: int = 0
    failure_at: int | None = None
    handle: Any = None                           # AgentHandle
    ended: bool = False
    started: bool = False


__all__ = ["ActivationPool", "ChildLock", "Activation"]
