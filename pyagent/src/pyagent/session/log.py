"""Session —— 只追加的事件日志（唯一真源）。

对应 dsh: packages/core/session/src/index.ts ``Session``。

- ``append(type, data, surface_op=...)``：同步追加、seq 递增
- 只有 surface 事件能带 ``surface_op``（非 surface 带 → ValueError）
- ``derive_messages()`` 从日志推导模型历史（SurfaceManager 增量缓存）
"""

from __future__ import annotations

import time
from typing import Any

from pyagent.kernel.events import event_registry

from .surface import SurfaceManager
from .types import SURFACE_EVENT_TYPES, SessionEvent

# 事件类型必须是已注册的（或目录外：见 append 的检查）
_KNOWN_EVENT_NAMES: frozenset[str] = event_registry.names()


class Session:
    """一个会话的事件日志 + 内存 store。

    对应 dsh: packages/core/session ``Session``。

    **模型可见 ⟺ 已记录**：任何要进模型历史的内容都必须先 append 成事件。
    """

    def __init__(self, session_id: str, *, persist: Any = None,
                 on_event: Any = None) -> None:
        """初始化会话日志（seq/表面/持久化/订阅回调）。"""
        self.id = session_id
        self.log: list[SessionEvent] = []
        self._next_seq = 1
        self._surface = SurfaceManager()
        # 持久化句柄（可选；JsonlPersistence）
        self._persist = persist
        # 事件订阅回调（可选；由 SessionsService 注入，注入后 append 时调用）
        self._on_event = on_event
        # 崩溃恢复时补出的合成事件（供诊断）
        self.repaired: list[SessionEvent] = []

    @property
    def surface(self) -> SurfaceManager:
        """表面管理器（nodes 表 + 推导缓存）。"""
        return self._surface

    @property
    def next_seq(self) -> int:
        """下一条事件的 seq。"""
        return self._next_seq

    def append(
        self,
        type_: str,
        data: Any,
        *,
        surface_op: Any = None,
        ignorable: bool | None = None,
    ) -> SessionEvent:
        """追加一条事件；返回它。

        - 非 surface 事件带 ``surface_op`` → ``ValueError``（Python 用运行期检查替代 TS 的编译期检查）
        - ``ignorable`` 默认 None（= 读者必须认识它）
        """
        if surface_op is not None and type_ not in SURFACE_EVENT_TYPES:
            raise ValueError(f"{type_} is not a surface event but carries surface_op")

        event = SessionEvent(
            type=type_,
            seq=self._next_seq,
            time=time.time(),
            data=data,
            ignorable=ignorable,
            surface_op=surface_op,
        )
        self._next_seq += 1
        self.log.append(event)
        self._surface.accept(event)       # 更新局部缓存

        if self._persist is not None:
            self._persist.enqueue(event)  # 异步落盘（不阻塞 append）
        if self._on_event is not None:
            self._on_event(self, event)   # 广播 session/event（订阅者）
        return event

    # 便捷方法：常见事件
    def append_user_message(self, message: Any) -> SessionEvent:
        """追加一条用户消息事件（便捷方法）。"""
        return self.append("user/message", message)

    def append_assistant_message(self, message: Any, *, turn: int = 0, step: int = 0,
                                 stream: list[Any] | None = None) -> SessionEvent:
        """追加一条助手消息事件（便捷方法）。"""
        from .types import AssistantMessageData

        return self.append("assistant/message",
                           AssistantMessageData(turn=turn, step=step,
                                                message=message, stream=stream))

    # ------------------------------------------------------------------ 推导

    def derive_messages(self) -> list[Any]:
        """从日志推导模型历史（增量）。"""
        return self._surface.derive_messages(self.log)

    def __len__(self) -> int:
        """日志中的事件数。"""
        return len(self.log)

    def __repr__(self) -> str:
        """调试表示（id / 事件数 / seq）。"""
        return f"<Session id={self.id!r} events={len(self.log)} seq={self._next_seq - 1}>"
