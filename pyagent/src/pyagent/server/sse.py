"""SSE 编码 + 事件广播总线。

对应 dsh: 前端通过 `/api/events` 订阅原始事件流（`session/event`），
以及审批请求的推送（`approval/request`）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any


def format_sse(event_name: str, payload: Any) -> str:
    """把 (event_name, payload) 编成 SSE 帧（```event: <name>\\ndata: <json>\\n\\n```）。"""
    data = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data}\n\n"


def format_heartbeat() -> str:
    """SSE 心跳（注释行，穿透空闲中间设备）。"""
    return ": ping\n\n"


class EventBus:
    """会话事件 + 审批事件的多订阅者广播总线。

    - ``subscribe()`` → asyncio.Queue（订阅后收到的所有消息）
    - ``publish(event_name, payload)`` → 推送给所有订阅者
    - 订阅者断开时 ``unsubscribe(queue)``
    """

    def __init__(self) -> None:
        """初始化事件总线（订阅者集合）。"""
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        """订阅：返回一个队列（收到所有后续消息）。"""
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """退订。"""
        self._subscribers.discard(q)

    @property
    def subscriber_count(self) -> int:
        """当前订阅者数量。"""
        return len(self._subscribers)

    def publish(self, event_name: str, payload: Any) -> None:
        """把 (event_name, payload) 推给所有订阅者。"""
        for q in list(self._subscribers):
            try:
                q.put_nowait((event_name, payload))
            except Exception:  # noqa: BLE001
                pass
