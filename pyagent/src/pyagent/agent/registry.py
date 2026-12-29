"""AgentRegistry —— ``ctx.agents`` 服务。

对应 dsh: packages/core/agent 的 AgentRegistry / ctx.agents。

- ``create(CreateAgentOptions)`` → ``AgentHandle``（disposer 是能力）
- ``get(id)`` → 裸 ``Agent``（无 dispose）—— 只有创建者持有 handle
- ``with_initiator(agent, coro_factory)``：发起者作用域传播（contextvars）
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any, Callable

from .types import AgentHandle, CreateAgentOptions

logger = logging.getLogger(__name__)

_initiator_var: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "pyagent_agent_initiator", default=None)


class AgentRegistry:
    """Agent 注册表（挂在 ``ctx.agents`` 上）。"""

    def __init__(self, ctx: Any) -> None:
        """初始化注册表（存 agent 与工厂）。"""
        self.ctx = ctx
        self._agents: dict[str, Any] = {}
        # 默认 factory：由 loop 插件注册（set_factory）
        self._factory: Callable[[CreateAgentOptions, Any], "AgentHandle"] | None = None

    # ------------------------------------------------------------------ 工厂

    def set_factory(self, factory: Callable[[CreateAgentOptions, Any], AgentHandle]) -> None:
        """注册 agent 工厂（由 TurnLoop 的插件注入）。"""
        self._factory = factory

    # ------------------------------------------------------------------ 创建

    def create(self, options: CreateAgentOptions, *,
               owner_ctx: Any = None) -> AgentHandle:
        """创建新 agent（返回句柄）。"""
        if options.session_id in self._agents:
            raise ValueError(f"agent {options.session_id!r} already exists")
        factory = self._factory
        if factory is None:
            raise RuntimeError("no agent factory registered (agent plugin not loaded?)")
        handle = factory(options, owner_ctx or self.ctx)
        self._agents[options.session_id] = handle.agent
        return handle

    def register(self, agent: Any) -> None:
        """登记一个已创建的 agent（供直接注入的 mock 实现）。"""
        if agent.id in self._agents:
            raise ValueError(f"agent {agent.id!r} already exists")
        self._agents[agent.id] = agent

    def get(self, agent_id: str) -> Any | None:
        """按 id 取裸 Agent（无 dispose）。"""
        return self._agents.get(agent_id)

    def remove(self, agent_id: str) -> None:
        """按 id 移除 agent 条目。"""
        self._agents.pop(agent_id, None)

    def all(self) -> list[Any]:
        """列出全部已注册 agent。"""
        return list(self._agents.values())

    # ------------------------------------------------------------------ 发起者作用域

    def with_initiator(self, agent: Any, thunk: Callable[[], Any]) -> Any:
        """在"发起者是 agent"的作用域内执行 thunk（同步/异步均可）。

        对应 dsh: ``withInitiator()``；简化：contextvars 单层。
        """
        token = _initiator_var.set(agent)
        try:
            return thunk()
        finally:
            _initiator_var.reset(token)

    def current_initiator(self) -> Any | None:
        """返回当前发起者 agent（无则 None）。"""
        return _initiator_var.get()


def require_initiator() -> Any:
    """取当前发起者；无则抛 RuntimeError（对应 dsh requireInitiator）。"""
    agent = _initiator_var.get()
    if agent is None:
        raise RuntimeError("no initiating agent in this context")
    return agent
