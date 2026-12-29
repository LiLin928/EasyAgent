"""SessionsService —— ``ctx.sessions`` 服务。

对应 dsh: packages/core/session/src/index.ts 的 session store + session/event。

职责：
- ``create(session_id)``：新建会话（**不写盘**；首个 append 才写）
- ``open(session_id)``：从磁盘恢复（含撕裂尾处理 + 崩溃修复），并注册到 store
- ``get(session_id)``
- ``append(...)``：向会话追加事件并广播 ``session/event``
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from pyagent.kernel.events import event_registry

from .log import Session
from .persistence import JsonlPersistence
from .repair import open_turn_closers
from .types import SessionEvent

logger = logging.getLogger(__name__)

# 会话事件总线（外部可用 ctx.on("session/event", ...)）
event_registry.register("session/event", SessionEvent)


class SessionsService:
    """会话存储服务（挂在 ``ctx.sessions`` 上）。"""

    def __init__(self, ctx: Any, *, root: Path | None = None) -> None:
        """初始化会话服务（root 为 None 时只内存）。"""
        self.ctx = ctx
        self._sessions: dict[str, Session] = {}
        # 持久化根目录（None → 只用内存，不写盘）
        self.root: Path | None = Path(root) if root is not None else None
        self._persists: dict[str, JsonlPersistence] = {}

    # ------------------------------------------------------------------ 生命周期

    def create(self, session_id: str) -> Session:
        """新建会话（惰性：现在不写盘；首个 append 才创建文件）。"""
        if session_id in self._sessions:
            raise ValueError(f"session {session_id!r} already exists")
        persist = None
        if self.root is not None:
            persist = JsonlPersistence(self.root, session_id)
            self._persists[session_id] = persist
        session = Session(session_id, persist=persist, on_event=self._on_session_event)
        self._sessions[session_id] = session
        return session

    def open(self, session_id: str) -> Session:
        """从磁盘恢复一个会话（读事件 → 撕裂尾 → 崩溃修复）。"""
        if session_id in self._sessions:
            return self._sessions[session_id]
        if self.root is None:
            raise FileNotFoundError("session storage root is not configured")
        persist = JsonlPersistence(self.root, session_id)
        events = persist.read_events()
        # 崩溃修复：补合成 closer（有 turn/start 无 turn/end、有 tool/call 无 tool/result）
        repaired = open_turn_closers(events)
        session = Session(session_id, persist=persist, on_event=self._on_session_event)
        session.log.extend(repaired)
        session._next_seq = (repaired[-1].seq + 1) if repaired else 1
        for ev in repaired:
            session.surface.accept(ev)
        # 记录补出的合成事件（诊断用）
        session.repaired = repaired[len(events):]
        self._sessions[session_id] = session
        self._persists[session_id] = persist
        return session

    def get(self, session_id: str) -> Session | None:
        """按 id 取会话（未找到返回 None）。"""
        return self._sessions.get(session_id)

    def remove(self, session_id: str) -> None:
        """关闭并移除一个会话（持久化 close + 释放锁）。"""
        self._sessions.pop(session_id, None)
        persist = self._persists.pop(session_id, None)
        if persist is not None:
            persist.close()

    # ------------------------------------------------------------------ 追加 / 广播

    def _on_session_event(self, session: Session, event: SessionEvent) -> None:
        """Session.append 触发时广播 session/event。"""
        try:
            self.ctx.emit("session/event", session, event)
        except Exception as exc:  # noqa: BLE001 – subscriber failure shouldn't kill append
            logger.warning("session/event subscriber failed: %s", exc)

    def append(self, session_id: str, type_: str, data: Any, *,
               surface_op: Any = None, ignorable: bool | None = None) -> SessionEvent:
        """向指定会话追加一条事件（会触发 session/event 广播）。"""
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"unknown session {session_id!r}")
        return session.append(type_, data, surface_op=surface_op, ignorable=ignorable)

    # ------------------------------------------------------------------ 持久化控制

    def flush(self, session_id: str) -> None:
        """让指定会话的持久化队列落盘。"""
        persist = self._persists.get(session_id)
        if persist is not None:
            persist.flush()

    def flush_all(self) -> None:
        """让所有会话的持久化队列落盘。"""
        for persist in self._persists.values():
            persist.flush()

    def close_all(self) -> None:
        """关闭所有会话的持久化（释放锁）。"""
        for persist in self._persists.values():
            persist.close()

    # ------------------------------------------------------------------ 查询

    def list_ids(self) -> list[str]:
        """列出已创建的会话 id。"""
        return list(self._sessions.keys())

    def __contains__(self, session_id: str) -> bool:
        """是否包含某会话 id。"""
        return session_id in self._sessions
