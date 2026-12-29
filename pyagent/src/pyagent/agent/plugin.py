"""M6 agent 服务插件：把 ``AgentRegistry`` 挂到 ``ctx.agents``，并注册 TurnLoop 工厂。

对应 dsh: packages/core/agent 的插件入口。

注意（spec 07-agent §2）：**契约与实现分离** —— 本插件把 ``TurnLoop``（实现）
接进 ``ctx.agents``（契约）。插件本身只依赖类型；替换循环只需换工厂。
"""

from __future__ import annotations

from typing import Any

from .loop import TurnLoop
from .registry import AgentRegistry
from .types import AgentHandle, CreateAgentOptions


class AgentPlugin:
    name = "agent"
    inject = ("sessions", "llm", "tools")

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 AgentRegistry（ctx.agents）并把 TurnLoop 工厂接上。"""
        cfg = config or {}
        svc = AgentRegistry(ctx)
        ctx.provide("agents", svc)

        # 工厂：创建 TurnLoop（唯一实现）
        def factory(options: CreateAgentOptions, owner_ctx: Any) -> AgentHandle:
            """工厂：创建会话 + TurnLoop，返回 AgentHandle（带 dispose）。"""
            sessions = ctx.resolve("sessions")
            session = _ensure_session(sessions, options.session_id)
            loop = TurnLoop(ctx, options, owner_ctx)

            async def _dispose() -> None:
                """拆除 agent：取消在跑轮次、卸载作用域、从注册表移除。"""
                loop._disposed = True
                try:
                    if loop.phase.kind == "running" and loop.phase.abort is not None:
                        loop.phase.abort.cancel({"kind": "disposed"})
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await loop.ctx.fiber.unload()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    svc.remove(options.session_id)
                except Exception:  # noqa: BLE001
                    pass

            handle = AgentHandle(agent=loop, _dispose=_dispose)
            loop.attach_session(session)
            return handle

        svc.set_factory(factory)

        # apply 时若已有声明式 agent 条目（dsh 的 declarative entries），
        # 这里不做（本实现按需通过 ctx.agents.create 创建）。


def _ensure_session(sessions: Any, session_id: str) -> Any:
    """取已有会话，没有则新建。"""
    existing = sessions.get(session_id)
    if existing is not None:
        return existing
    return sessions.create(session_id)


default = AgentPlugin()
