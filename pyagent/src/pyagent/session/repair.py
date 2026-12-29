"""崩溃恢复：补合成 closer（open_turn_closers）。

对应 dsh: packages/core/session/src/repair.ts ``openTurnClosers()``。

规则（规格 03-session §7.3）：

- 有 ``turn/start`` 但没有对应 ``turn/end`` → 补一条合成 turn/end
  （``reason = aborted + interrupted``）
- 有 ``tool/call`` 但没有对应 ``tool/result`` → 补一条合成 tool/result
  （``is_error=True, content=[text("tool outcome unknown after interruption")]``）

**补 closer 为什么必要**：否则恢复后的日志"有 call 无 result"，下一步
``derive_messages()`` 会派生出协议非法历史——模型可能直接报错。
"""

from __future__ import annotations

import time
from typing import Any

from .types import (
    Aborted,
    ToolResultData,
    TurnEndData,
    TurnStartData,
)

_INTERRUPTED_TEXT = "tool outcome unknown after interruption"


def open_turn_closers(events: list[Any]) -> list[Any]:
    """返回补全后的新事件列表（不修改原列表）。

    按顺序扫描：
    - 跟踪当前打开的 turn（turn/start 未闭合）
    - 跟踪未解决的 tool/call（按 call_id，配对 tool/result）
    - 结束时若缺 turn/end / tool/result，追加合成事件
    """
    out: list[Any] = list(events)
    next_seq = (out[-1].seq + 1) if out else 1
    now = time.time()

    # 当前打开的 turn
    open_turn: int | None = None
    # 未闭合的 tool/call：call_id → (turn, step)
    open_calls: dict[str, tuple[int, int]] = {}
    # 已经出现过 turn/end 的 turn 号集合（用于判断 turn 是否已关闭）
    closed: set[int] = set()

    from .types import SessionEvent

    for ev in out:
        t = ev.type
        if t == "turn/start":
            open_turn = getattr(ev.data, "turn", None)
        elif t == "turn/end":
            turn = getattr(ev.data, "turn", None)
            closed.add(turn)
            if open_turn == turn:
                open_turn = None
            # 若 turn 关闭仍有未解决 call，结果仍须补（下面统一处理）
        elif t == "tool/call":
            cid = getattr(ev.data, "call_id", None)
            if cid is not None:
                open_calls[cid] = (
                    getattr(ev.data, "turn", 0),
                    getattr(ev.data, "step", 0),
                )
        elif t == "tool/result":
            cid = getattr(ev.data, "call_id", None)
            if cid is not None:
                open_calls.pop(cid, None)

    # 先补 tool/result（在对应 turn 结束之前需要存在）
    for cid, (turn, step) in open_calls.items():
        out.append(SessionEvent(
            type="tool/result",
            seq=next_seq,
            time=now,
            data=ToolResultData(
                turn=turn,
                step=step,
                call_id=cid,
                content=[{"type": "text", "text": _INTERRUPTED_TEXT}],
                is_error=True,
            ),
            surface_op="append",
        ))
        next_seq += 1

    # 再补 turn/end（如果 turn 仍打开）
    if open_turn is not None and open_turn not in closed:
        out.append(SessionEvent(
            type="turn/end",
            seq=next_seq,
            time=now,
            data=TurnEndData(turn=open_turn,
                             reason=Aborted(reason={"kind": "interrupted"})),
        ))
        next_seq += 1

    return out
