"""Inbox —— 输入队列（next-turn / next-step 两个槽位）。

对应 dsh: packages/core/agent-loop/src/inbox.ts 的 inbox 投影。

- ``next-turn``：进"下一轮"队列（用户发消息）
- ``next-step``：进"下一步"队列（工具结果回调、steer）
- ``claim(...)``：领取输入（next-step 先，若 target='next-turn' 再领一条 next-turn）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

InboxTarget = Literal["next-turn", "next-step"]


@dataclass
class Inbox:
    """两个槽位的输入队列（对应 dsh 的 inbox 投影）。"""

    next_turn: list[Any] = field(default_factory=list)
    next_step: list[Any] = field(default_factory=list)

    # ------------------------------------------------------------------ 入队

    def push(self, message: Any, target: InboxTarget = "next-turn") -> None:
        """把一条消息放入队列：``next-turn`` 进下一轮，``next-step`` 进下一步。"""
        if target == "next-turn":
            self.next_turn.append(message)
        else:
            self.next_step.append(message)

    # ------------------------------------------------------------------ 查询

    @property
    def has_pending(self) -> bool:
        """两个槽位是否还有待处理消息。"""
        return bool(self.next_turn) or bool(self.next_step)

    def __len__(self) -> int:
        """队列中消息总数。"""
        return len(self.next_turn) + len(self.next_step)

    # ------------------------------------------------------------------ 领取

    def claim(self, target: InboxTarget = "next-turn") -> list[Any]:
        """领取输入：next-step 全部 + 若 target='next-turn' 则再领一条 next-turn。

        对应 dsh: ``claimPending`` 的语义。
        """
        claimed = list(self.next_step)
        self.next_step.clear()
        if target == "next-turn" and self.next_turn:
            claimed.append(self.next_turn.pop(0))
        return claimed

    def clear(self) -> None:
        """清空两个槽位（先清 next-step 再清 next-turn，对应 dsh）。"""
        self.next_step.clear()
        self.next_turn.clear()
