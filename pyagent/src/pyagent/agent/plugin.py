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
        # agent 对象 → 其 AgentHandle（dispose 时用于先子后父释放）
        _handles: dict[int, AgentHandle] = {}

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
            # fork 的 seed：把父级已完成轮次的前缀作为子会话的初始历史（一次性快照）
            seed = getattr(options, "seed", None)
            if seed:
                _apply_seed(session, seed)
            loop = TurnLoop(ctx, options, owner_ctx)

            async def _dispose() -> None:
                """拆除 agent：先子树（子先于父）、再取消自身轮次、卸载作用域、从注册表移除。"""
                # 对应 dsh drainDescendants：先释放 owned children，再释放自身
                for child in svc.children_of(options.session_id):
                    try:
                        child_handle = _handles.get(id(child))
                        if child_handle is not None:
                            await child_handle.dispose()
                    except Exception:  # noqa: BLE001
                        pass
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
            _handles[id(loop)] = handle
            loop.attach_session(session)
            # setup 在会话/句柄就绪之后调用（scoped 视图：agent.ctx / 子 session 可写）
            setup = getattr(options, "setup", None)
            if setup is not None:
                try:
                    setup(loop.ctx, loop)
                except Exception:  # noqa: BLE001
                    raise
            return handle

        svc.set_factory(factory)

        # apply 时若已有声明式 agent 条目（dsh 的 declarative entries），
        # 这里不做（本实现按需通过 ctx.agents.create 创建）。


def _apply_seed(session: Any, seed: tuple[Any, ...]) -> None:
    """把 seed 事件作为子会话的初始历史（一次性快照）。

    对应 dsh fork 的 seed：子级从父级已完成轮次的前缀开始。

    注意：子级后续 ``system/message`` 用 ``SurfaceReplace(0,0)`` 替换节点 0；
    若 seed 里没有节点 0（system/message），它会占用 seeded 前缀的首个节点并把
    父级历史挤掉。因此在 seed 开头放一个占位 system/message 作为节点 0，
    这样后续系统提示替换的是占位而不是父级历史。
    """
    try:
        events = list(seed)
        if not events:
            return
        from dataclasses import replace as _dc_replace

        from pyagent.llm import SystemMessage, TextBlock
        from pyagent.session.types import SystemMessageData

        # seed 事件来自父会话（seq 从 1 开始不带 system 节点）；重新编号为子会话的 seq 1..N
        # 并补一个占位 system/message 作为节点 0（后续 system/message 的 replace(0,0) 会替换它，
        # 而不是替换掉 seed 的第一个节点）。
        placeholder = type(events[0])(
            type="system/message",
            seq=1,
            time=0.0,
            data=SystemMessageData(turn=0, step=0, message=SystemMessage(content=(TextBlock(text=""),))),
            surface_op=None,
        )
        renumbered: list[Any] = []
        seq = 2
        for ev in events:
            try:
                new_ev = _dc_replace(ev, seq=seq)
            except Exception:  # noqa: BLE001 – 不可变 dataclass 都应支持 replace
                new_ev = ev
            renumbered.append(new_ev)
            seq += 1
        session.log.append(placeholder)
        session._surface.accept(placeholder)       # type: ignore[attr-defined]
        for ev in renumbered:
            session.log.append(ev)
            session._surface.accept(ev)            # type: ignore[attr-defined]
        session._next_seq = max(getattr(session, "_next_seq", 1), seq)   # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        logger.warning("apply seed failed: %s", exc)


def _retryable_failure(failure: Any) -> bool:
    """该 LlmFailure 是否可重试（看 code 是否在 RETRYABLE_CODES 里）。"""
    try:
        from pyagent.llm.types import is_retryable
        return bool(is_retryable(failure))
    except Exception:  # noqa: BLE001
        code = getattr(failure, "code", None)
        return code in ("SERVER", "RATE_LIMIT", "TIMEOUT", "TRANSPORT", "EMPTY_RESPONSE")


def _ensure_session(sessions: Any, session_id: str) -> Any:
    """取已有会话；内存没有则尝试从磁盘恢复（JSONL），再没有才新建。

    多项目/重启恢复依赖这一步：``p1/A`` 的 session 在磁盘有 JSONL 时
    用 ``sessions.open`` 恢复（含历史），否则 ``sessions.create``。
    """
    existing = sessions.get(session_id)
    if existing is not None:
        return existing
    open_fn = getattr(sessions, "open", None)
    if callable(open_fn):
        try:
            return open_fn(session_id)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("session restore for %s failed: %s", session_id, exc)
    return sessions.create(session_id)


def _session_has_disk(sessions: Any, session_id: str) -> bool:
    """磁盘上是否已有该会话的 JSONL（用于判断能否恢复）。"""
    open_fn = getattr(sessions, "open", None)
    if not callable(open_fn):
        return False
    if sessions.get(session_id) is not None:
        return True
    try:
        open_fn(session_id)
        return True
    except FileNotFoundError:
        return False
    except Exception:  # noqa: BLE001
        return False


default = AgentPlugin()
