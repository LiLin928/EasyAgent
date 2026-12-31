"""进程内 fork provider。

对应 dsh: packages/subagent/subagent-fork-in-process。

- 子级从父级**已完成轮次**的前缀开始（最后一个 ``turn/end`` 之前，含该事件）；
- 进行中的轮次不在种子内（无法构成有效子会话）；
- 种子是一次性快照：fork 之后父级新写的事件不会进入子级。
"""

from __future__ import annotations

from typing import Any


class ForkProvider:
    """继承父级已完成对话的前缀的进程内子级。"""

    name: str = "fork"
    capabilities: frozenset[str] = frozenset({"agent_options", "output_schema", "depth_limit"})
    inherits_parent_context: bool = True

    def __init__(self, name: str = "fork") -> None:
        self.name = name

    async def prepare_continuable(self, request: Any) -> dict[str, Any]:
        """取父级日志中最后一个 ``turn/end`` 之前的连续前缀作为 seed。"""
        parent = getattr(request, "parent", None)
        session = getattr(parent, "session", None) if parent is not None else None
        events = list(getattr(session, "log", None) or [])
        return {"seed": completed_turn_prefix(events)} if completed_turn_prefix(events) else {}

    # 兼容 provider 协议命名
    async def prepare(self, request: Any) -> dict[str, Any]:
        return await self.prepare_continuable(request)


def completed_turn_prefix(events: Any) -> list[Any]:
    """返回最后一个 ``turn/end`` 之前的连续事件前缀（含该 turn/end）；没有则空。"""
    items = list(events)
    last_end_index = -1
    for i, ev in enumerate(items):
        if getattr(ev, "type", None) == "turn/end":
            last_end_index = i
    if last_end_index < 0:
        return []
    return items[: last_end_index + 1]


__all__ = ["ForkProvider", "completed_turn_prefix"]
