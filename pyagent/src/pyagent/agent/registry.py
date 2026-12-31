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
        # 运行期所有权：child_id → parent Agent（对应 dsh 的 owner / isOwnedBy）
        self._owner: dict[str, Any] = {}
        # 父 id → 直接子 id 列表（保持创建顺序）
        self._children: dict[str, list[str]] = {}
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
        parent = getattr(options, "parent_agent", None)
        if parent is not None:
            self._owner[options.session_id] = parent
            self._children.setdefault(parent.id, []).append(options.session_id)
        # setup 回调：在会话/句柄就绪后调用（scoped 视图：agent.ctx / 子 session 可写）
        setup = getattr(options, "setup", None)
        if setup is not None:
            setup(getattr(handle.agent, "ctx", None), handle.agent)
        return handle

    def register(self, agent: Any, *, parent: Any | None = None) -> None:
        """登记一个已创建的 agent（供直接注入的 mock 实现）。"""
        if agent.id in self._agents:
            raise ValueError(f"agent {agent.id!r} already exists")
        self._agents[agent.id] = agent
        if parent is not None:
            self._owner[agent.id] = parent
            self._children.setdefault(parent.id, []).append(agent.id)

    def get(self, agent_id: str) -> Any | None:
        """按 id 取裸 Agent（无 dispose）。"""
        return self._agents.get(agent_id)

    def remove(self, agent_id: str) -> None:
        """按 id 移除 agent 条目（同时清理所有权关系）。"""
        self._agents.pop(agent_id, None)
        parent = self._owner.pop(agent_id, None)
        if parent is not None:
            siblings = self._children.get(parent.id)
            if siblings and agent_id in siblings:
                siblings.remove(agent_id)
            if siblings == []:
                self._children.pop(parent.id, None)

    def all(self) -> list[Any]:
        """列出全部已注册 agent。"""
        return list(self._agents.values())

    # ------------------------------------------------------------------ 运行期所有权

    def owner_of(self, agent_id: str) -> Any | None:
        """取创建该 agent 的父 agent（顶层/未知返回 None）。"""
        return self._owner.get(agent_id)

    def is_owned_by(self, agent_id: str, owner: Any) -> bool:
        """该 agent 是否由 ``owner`` 这个确切的活体父 agent 创建（对应 dsh isOwnedBy）。"""
        return self._owner.get(agent_id) is owner

    def children_of(self, owner_id: str) -> list[Any]:
        """列出某父 agent 的直接子 agent（按创建顺序）。"""
        ids = list(self._children.get(owner_id, ()))
        return [self._agents[i] for i in ids if i in self._agents]

    def roots(self) -> list[Any]:
        """列出没有父 agent 的顶层 agent。"""
        return [a for aid, a in self._agents.items() if aid not in self._owner]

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
