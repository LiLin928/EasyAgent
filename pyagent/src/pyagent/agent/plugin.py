"""M6 agent 服务插件：把 ``AgentRegistry`` 挂到 ``ctx.agents``，并注册 TurnLoop 工厂。

对应 dsh: packages/core/agent 的插件入口。

注意（spec 07-agent §2）：**契约与实现分离** —— 本插件把 ``TurnLoop``（实现）
接进 ``ctx.agents``（契约）。插件本身只依赖类型；替换循环只需换工厂。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .loop import TurnLoop
from .registry import AgentRegistry
from .types import AgentHandle, CreateAgentOptions, RetryAction

logger = logging.getLogger(__name__)

#: 默认请求错误重试策略（provider 5xx / 429 / 超时 / 传输错误时的硬上限）。
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 0.8


class AgentPlugin:
    name = "agent"
    inject = ("sessions", "llm", "tools")

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 AgentRegistry（ctx.agents）并把 TurnLoop 工厂接上。"""
        cfg = config or {}
        svc = AgentRegistry(ctx)
        ctx.provide("agents", svc)

        # 请求错误自动重试（agent/request-error waterfall）：可重试的 LlmFailure
        # （SERVER / RATE_LIMIT / TIMEOUT / TRANSPORT / EMPTY_RESPONSE）在有剩余
        # 次数时返回 RetryAction(kind='retry')；退避在 loop 重试前完成（见下）。
        max_retries = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES))
        backoff = float(cfg.get("retry_backoff_seconds", DEFAULT_RETRY_BACKOFF_SECONDS))
        max_retries = max(0, min(max_retries, 5))

        async def on_request_error(payload: dict[str, Any], nxt: Any) -> Any:
            failure = payload.get("failure")
            if failure is not None and not _retryable_failure(failure):
                return await nxt()
            if backoff > 0:
                try:
                    await asyncio.sleep(backoff)
                except Exception:  # noqa: BLE001
                    pass
            return RetryAction(kind="retry")

        if max_retries > 0:
            # prepend：放在用户注册的监听者之前，用户监听者仍可覆盖结果
            ctx.on("agent/request-error", on_request_error, prepend=True)
        # 把上限写到 ctx 供 loop 读取（loop 里已有硬上限 10；这里收紧到配置值）
        ctx.provide("agent_retry_policy", {"max_retries": max_retries, "backoff_seconds": backoff})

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


def _retryable_failure(failure: Any) -> bool:
    """该 LlmFailure 是否可重试（看 code 是否在 RETRYABLE_CODES 里）。"""
    try:
        from pyagent.llm.types import is_retryable
        return bool(is_retryable(failure))
    except Exception:  # noqa: BLE001
        code = getattr(failure, "code", None)
        return code in ("SERVER", "RATE_LIMIT", "TIMEOUT", "TRANSPORT", "EMPTY_RESPONSE")


def _ensure_session(sessions: Any, session_id: str) -> Any:
    """取已有会话，没有则新建。"""
    existing = sessions.get(session_id)
    if existing is not None:
        return existing
    return sessions.create(session_id)


default = AgentPlugin()
