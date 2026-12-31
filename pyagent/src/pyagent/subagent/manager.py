"""SubagentManager —— 受管理的 activation 生命周期。

对应 dsh: packages/subagent/subagent/src/manager.ts（简化：单进程、无冷恢复）。

- 启动（深度校验、容量预留、创建子 agent、写 descriptor/catalog、投递初始任务）；
- 结算（子级空闲 + 无后代 + inbox 空 → 取最终输出 + 停止原因 → 释放资源 →
  可选向父级投递结算通知 → resolve result）；
- 相邻消息（send_message）、中断（interrupt）、等待（wait_for_children）、
  排空（drain_descendants）。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Any

from pyagent.agent import CreateAgentOptions
from pyagent.llm import TextBlock, UserMessage

from .activation import Activation, ActivationPool, ChildLock
from .assistant_output import final_assistant_output
from .messages import create_agent_message, create_settlement_message
from .types import (
    ACTIVATION_LIMIT_REACHED,
    DEPTH_EXCEEDED,
    DUPLICATE_CHILD,
    NOT_CONTINUABLE,
    NO_ACTIVATION,
    PARENT_MISSING,
    UNAUTHORIZED,
    SUBAGENT_CATALOG_EVENT,
    SUBAGENT_DESCRIPTOR_EVENT,
    SUBAGENT_END_EVENT,
    SUBAGENT_START_EVENT,
    SubagentActivation,
    SubagentCatalogData,
    SubagentDescriptorData,
    SubagentError,
    SubagentRequest,
    SubagentResult,
    SubagentRunEndInfo,
    SubagentRunInfo,
)

logger = logging.getLogger(__name__)

#: 子级默认可见工具里要剔除的委派/控制工具（避免无限递归；控制工具子级默认不可用）
DELEGATION_TOOL_NAMES: frozenset[str] = frozenset({
    "subagent", "subagent_fork", "send_message", "interrupt_agent", "list_agents",
})

#: 子级运行时上下文里的委派范围声明（对应 dsh SUBAGENT_DELEGATION_CONTEXT）
SUBAGENT_DELEGATION_CONTEXT = (
    "You are a delegated subagent: your permission scope was fixed when you were started "
    "and cannot be widened from inside this session — operations that require approval are "
    "rejected automatically. When the task needs access beyond that scope, do not retry the "
    "denied operation; state the limitation in your reply so the delegating agent can handle it."
)


def _cell_text(message: Any) -> str:
    """取 UserMessage.content 里的文本（debug/断言用）。"""
    parts: list[str] = []
    for b in getattr(message, "content", ()) or ():
        t = getattr(b, "text", None)
        if isinstance(t, str):
            parts.append(t)
    return "\n".join(parts)


class SubagentManager:
    """激活管理器（由 SubagentService 延迟创建）。"""

    def __init__(self, ctx: Any, service: Any) -> None:
        self.ctx = ctx
        self.service = service
        self._activations: dict[str, Activation] = {}
        self._pools: dict[int, ActivationPool] = {}
        self._locks = ChildLock()
        self._watchers: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ 辅助

    def _agents(self) -> Any:
        return self.ctx.try_resolve("agents")

    def _sessions(self) -> Any:
        return self.ctx.try_resolve("sessions")

    def _root_pool(self, parent: Any) -> ActivationPool:
        key = id(parent)
        pool = self._pools.get(key)
        if pool is None:
            pool = ActivationPool()
            self._pools[key] = pool
        return pool

    def activation_of(self, child_id: str) -> Activation | None:
        return self._activations.get(child_id)

    def _depth_of(self, agent: Any) -> int:
        meta = getattr(agent, "meta", None) or {}
        try:
            return int(meta.get("delegation_depth") or 0)
        except (TypeError, ValueError):
            return 0

    def _child_options_dict(self, agent: Any, requested: dict[str, Any] | None) -> dict[str, Any]:
        """解析子级 options（provider/model 等），叠加请求覆盖。"""
        opts = getattr(agent, "options", None)
        out: dict[str, Any] = {}
        for key in ("provider", "model", "max_parallel_tool_calls", "max_turns"):
            if hasattr(opts, key):
                out[key] = getattr(opts, key)
        if isinstance(requested, dict):
            for key in ("provider", "model", "max_parallel_tool_calls", "max_turns"):
                if key in requested and requested[key] is not None:
                    out[key] = requested[key]
        return out

    # ------------------------------------------------------------------ 启动

    async def start_activation(self, spec: Any) -> SubagentActivation:
        """启动一次受管理的委派（spec 需带 parent / provider / request / delivery）。"""
        parent = getattr(spec, "parent", None)
        provider_name = getattr(spec, "provider", None)
        request: SubagentRequest = getattr(spec, "request", None)
        delivery = getattr(spec, "delivery", "parent")
        if parent is None or request is None:
            raise SubagentError(PARENT_MISSING, "start_activation requires parent and request")
        agents = self._agents()
        if agents is None or agents.get(getattr(parent, "id", "")) is not parent:
            raise SubagentError(UNAUTHORIZED, "subagent creation requires the exact live parent agent")
        provider = self.service.get_provider(provider_name)
        if provider is None:
            raise SubagentError("PROVIDER_NOT_FOUND", f"no subagent provider named {provider_name!r}")

        # 深度检查（父级深度 + 1 不得超过上限）
        max_depth = self.service.resolve_max_depth(request.max_depth)
        child_depth = self._depth_of(parent) + 1
        if max_depth is not None and child_depth > max_depth:
            raise SubagentError(DEPTH_EXCEEDED, f"subagent depth {child_depth} exceeds maxDepth {max_depth}")

        # 容量：每棵 activation 树共享一个池（根父级建池，后代继承同一个池）
        pool = self._root_pool(parent)
        try:
            release_slot = pool.reserve(self.service.max_active)
        except SubagentError:
            raise

        child_id = getattr(spec, "child_id", None) or f"sub-{uuid.uuid4().hex[:12]}"
        if child_id in self._activations:
            release_slot()
            raise SubagentError(DUPLICATE_CHILD, f"child {child_id!r} already exists")

        parent_meta = getattr(parent, "meta", None) or {}
        cwd = request.cwd or parent_meta.get("cwd") or ""
        if cwd and not Path(cwd).is_absolute():
            parent_cwd = parent_meta.get("cwd") or Path.cwd()
            cwd = str((Path(parent_cwd) / cwd).resolve())

        try:
            prep = await provider.prepare_continuable(
                _ContinuableReq(cwd=cwd, session_id=child_id, parent=parent, signal=getattr(spec, "signal", None))
            )
        except Exception as exc:  # noqa: BLE001
            release_slot()
            raise SubagentError("PROVIDER_PREPARE_FAILED", str(exc)) from exc
        seed = (prep or {}).get("seed") if isinstance(prep, dict) else None

        loop = asyncio.get_running_loop()
        result_future: asyncio.Future = loop.create_future()
        run_id = uuid.uuid4().hex

        from pyagent.session.types import UserMessageData  # noqa: F401  (类型提示)

        child_options = self._child_options_dict(parent, request.agent_options)
        opts_kwargs: dict[str, Any] = {}
        if "provider" in child_options:
            opts_kwargs["provider"] = child_options["provider"]
        if "model" in child_options:
            opts_kwargs["model"] = child_options["model"]
        if "max_parallel_tool_calls" in child_options:
            opts_kwargs["max_parallel_tool_calls"] = child_options["max_parallel_tool_calls"]
        if "max_turns" in child_options:
            opts_kwargs["max_turns"] = child_options["max_turns"]

        from pyagent.agent.types import AgentOptions

        parent_options = getattr(parent, "options", None)
        out_options = AgentOptions(
            provider=opts_kwargs.get("provider", getattr(parent_options, "provider", "deepseek")),
            model=opts_kwargs.get("model", getattr(parent_options, "model", "deepseek-chat")),
            max_parallel_tool_calls=opts_kwargs.get(
                "max_parallel_tool_calls", getattr(parent_options, "max_parallel_tool_calls", 4)),
            max_turns=opts_kwargs.get("max_turns", getattr(parent_options, "max_turns", 20)),
        )

        meta = {
            **parent_meta,
            "cwd": cwd or parent_meta.get("cwd", ""),
            "parent_session": getattr(parent, "id", ""),
            "origin": "subagent",
            "delegation_depth": child_depth,
            "is_seeded": bool(seed),
        }
        if cwd:
            meta["cwd"] = cwd

        # setup：写入 descriptor、限制子级工具面、委派声明、approval 钉 never
        descriptor = SubagentDescriptorData(
            mode="continuable",
            provider=provider_name,
            label=request.label or "",
            agent_provider=out_options.provider,
            agent_model=out_options.model,
            depth=child_depth,
            parent_session=getattr(parent, "id", ""),
        )
        child_tools_view = self._delegation_tool_names(parent)

        def setup(child_ctx: Any, child: Any) -> None:
            # 1) 子日志 descriptor（仅记日志，非 surface）
            try:
                child.session.append(SUBAGENT_DESCRIPTOR_EVENT, descriptor)
            except Exception as exc:  # noqa: BLE001
                logger.warning("append subagent/descriptor failed: %s", exc)
            # 2) 子级工具面：父级可见工具 − 委派/控制工具
            if child_tools_view:
                try:
                    child_ctx.tools.restrict(allow=list(child_tools_view))
                except Exception:  # noqa: BLE001
                    pass
            # 3) 委派范围声明（运行时上下文，不污染系统提示词）
            sp = child_ctx.try_resolve("system_prompt")
            if sp is not None:
                try:
                    from pyagent.prompt.types import CONTEXT_ORDERS, ContextSection

                    sp.context(ContextSection(
                        name="subagent:delegation",
                        order=CONTEXT_ORDERS.get("SUBAGENT_DELEGATION", 120),
                        text=lambda _ctx: SUBAGENT_DELEGATION_CONTEXT,
                    ), scope=child)
                except Exception:  # noqa: BLE001
                    pass
            # 4) 审批钉 never：子级不能自己提权（fail-closed）
            approval = child_ctx.try_resolve("approval")
            if approval is not None:
                try:
                    approval.set_policy(getattr(child, "id", None), "never")
                except Exception:  # noqa: BLE001
                    pass

        try:
            handle = agents.create(CreateAgentOptions(
                session_id=child_id,
                parent_agent=parent,
                meta=meta,
                options=out_options,
                setup=setup,
                seed=tuple(seed) if seed else None,
            ))
        except Exception:
            release_slot()
            raise

        child = handle.agent
        child_session = getattr(child, "session", None)

        # 父级目录事实（仅记日志）
        try:
            parent_session = getattr(parent, "session", None)
            if parent_session is not None:
                parent_session.append(SUBAGENT_CATALOG_EVENT, SubagentCatalogData(
                    child_id=child_id,
                    label=request.label or "",
                    mode="continuable",
                    created_at=__import__("time").time(),
                    provider=provider_name,
                ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("append subagent/catalog failed: %s", exc)

        activation = Activation(
            child_id=child_id,
            run_id=run_id,
            parent=parent,
            provider=provider_name,
            delivery=delivery,
            result_future=result_future,
            release_slot=release_slot,
            owned_children=set(),
            output_start_seq=(len(getattr(child_session, "log", []) or []) if child_session is not None else 0),
            handle=handle,
        )
        self._activations[child_id] = activation
        self.service._manager = self

        # 父级 owned_children 记录（用于父级等待/排空）
        parent_act = self._activations.get(getattr(parent, "id", ""))
        if parent_act is not None:
            parent_act.owned_children.add(child_id)

        # 生命周期事件：start
        self._emit_start(activation)

        # 初始任务：作为子级的第一条用户消息
        try:
            child.followup(UserMessage(content=(TextBlock(text=request.prompt),)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("subagent initial prompt delivery failed: %s", exc)

        # 结算监视
        self._watchers[child_id] = asyncio.create_task(self._watch(activation))
        return SubagentActivation(
            child_id=child_id,
            run_id=run_id,
            parent=parent,
            provider=provider_name,
            delivery=delivery,
            result_future=result_future,
            dispose=lambda cid=child_id: self._dispose(cid),
            started=True,
        )

    # ------------------------------------------------------------------ 子级工具面

    def _delegation_tool_names(self, parent: Any) -> list[str]:
        """子级可见工具名：父级可见集合 − 委派/控制工具（无 tools 服务返回空）。"""
        tools = self.ctx.try_resolve("tools")
        if tools is None:
            return []
        try:
            visible = tools.visible(parent)
        except Exception:  # noqa: BLE001
            return []
        return [name for name in visible if name not in DELEGATION_TOOL_NAMES]

    # ------------------------------------------------------------------ 结算

    async def _watch(self, activation: Activation) -> None:
        """等待子级空闲 → 结算（取输出、停止原因、释放资源、通知父级、resolve result）。"""
        child = getattr(activation.handle, "agent", None) if activation.handle is not None else None
        if child is None:
            return
        # 先等初始任务被消费、子级进入 running（否则 when_idle 会立刻返回）
        try:
            for _ in range(200):
                if getattr(child, "status", "idle") == "running" or getattr(activation, "ended", False):
                    break
                await asyncio.sleep(0.01)
        except Exception:  # noqa: BLE001
            pass
        try:
            # 先等初始任务被消费（子级进入 running）
            await asyncio.sleep(0)
            while True:
                try:
                    await child.when_idle()
                except Exception:  # noqa: BLE001
                    break
                inbox = getattr(child, "inbox", None)
                pending = bool(getattr(inbox, "has_pending", False)) if inbox is not None else False
                if pending:
                    # 还有待处理输入 → 再等一轮
                    await asyncio.sleep(0)
                    continue
                if activation.owned_children:
                    await asyncio.sleep(0)
                    continue
                if getattr(activation, "ended", False):
                    return
                break
        except Exception as exc:  # noqa: BLE001
            logger.warning("subagent watcher failed: %s", exc)

        await self._settle(activation)

    async def _settle(self, activation: Activation) -> None:
        """结算一次 activation：捕获结果 → 释放资源 → 通知 → resolve。"""
        if activation.ended:
            return
        activation.ended = True
        lock = self._locks.lock_for(activation.child_id)
        async with lock:
            child = getattr(activation.handle, "agent", None) if activation.handle is not None else None
            session = getattr(child, "session", None) if child is not None else None
            events = list(getattr(session, "log", []) or []) if session is not None else []
            suffix = events[activation.output_start_seq:]
            output = final_assistant_output(suffix)
            stop_reason = self._stop_reason(events, activation)
            result = SubagentResult(output=output, stop_reason=stop_reason)

            # 释放资源（先于父级通知/resolve）
            try:
                if activation.handle is not None:
                    await activation.handle.dispose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("subagent handle dispose failed: %s", exc)
            try:
                if activation.release_slot is not None:
                    activation.release_slot()
            except Exception:  # noqa: BLE001
                pass
            self._activations.pop(activation.child_id, None)
            parent_act = self._activations.get(getattr(activation.parent, "id", ""))
            if parent_act is not None:
                parent_act.owned_children.discard(activation.child_id)

            # 通知父级（delivery == "parent"）
            if activation.delivery == "parent":
                self._notify_parent(activation, result)

            # 生命周期事件：end
            self._emit_end(activation, result)

            # resolve result
            if activation.result_future is not None and not activation.result_future.done():
                activation.result_future.set_result(result)

    def _stop_reason(self, events: list[Any], activation: Activation) -> str:
        """子级最后一轮 turn/end 的 kind → SubagentStopReason。"""
        for ev in reversed(events):
            if getattr(ev, "type", None) == "turn/end":
                kind = _reason_kind(getattr(ev, "data", None))
                if kind == "aborted":
                    return "aborted"
                if kind == "max-tokens":
                    return "max_tokens"
                if kind == "error":
                    return "error"
                if kind == "blocked":
                    return "refusal"
                return "completed"
        if activation.failure_at is not None:
            return "error"
        return "completed"

    def _notify_parent(self, activation: Activation, result: SubagentResult) -> None:
        """向父级投递结算通知（父 idle → steer 唤醒；父忙 → steer 投递）。"""
        parent = activation.parent
        try:
            message = create_settlement_message(activation.child_id, result, continuable=True)
            parent.steer(message)
        except Exception as exc:  # noqa: BLE001
            logger.warning("subagent settlement notice delivery failed: %s", exc)

    def _emit_start(self, activation: Activation) -> None:
        try:
            self.ctx.emit(SUBAGENT_START_EVENT, SubagentRunInfo(
                run_id=activation.run_id, provider=activation.provider,
                child_id=activation.child_id, local=True,
            ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("emit subagent/start failed: %s", exc)

    def _emit_end(self, activation: Activation, result: SubagentResult) -> None:
        try:
            self.ctx.emit(SUBAGENT_END_EVENT, SubagentRunEndInfo(
                run_id=activation.run_id, provider=activation.provider,
                child_id=activation.child_id, local=True,
                stop_reason=result.stop_reason,
                last_assistant_message=tuple(result.output),
            ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("emit subagent/end failed: %s", exc)

    # ------------------------------------------------------------------ 释放

    async def _dispose(self, child_id: str) -> None:
        """释放一次 activation（幂等）：dispose 后代 → dispose 自身 → 结算。"""
        activation = self._activations.get(child_id)
        if activation is None:
            return
        # 先释放后代
        for owned in list(activation.owned_children):
            try:
                await self._dispose(owned)
            except Exception:  # noqa: BLE001
                pass
        await self._settle(activation)

    async def drain_descendants(self, parent: Any) -> None:
        """释放父级下方全部后代 activation。"""
        parent_id = getattr(parent, "id", "")
        for child in list(self._agents().children_of(parent_id)) if self._agents() is not None else []:
            await self._dispose(getattr(child, "id", ""))

    async def wait_for_children(self, parent: Any) -> bool:
        """等待父级仍在跑的后代（不取消）。返回是否等待过。"""
        parent_id = getattr(parent, "id", "")
        agents = self._agents()
        children = agents.children_of(parent_id) if agents is not None else []
        pending = [c for c in children if getattr(c, "status", None) == "running"]
        if not pending:
            return False
        for c in pending:
            try:
                await c.when_idle()
            except Exception:  # noqa: BLE001
                pass
        return True

    # ------------------------------------------------------------------ 控制

    async def send_message(self, sender: Any, target_id: str, content: str, signal: Any = None) -> str:
        """向相邻 agent 发消息（只允许父↔直接子）；返回 messageId。目标不在线则抛错。"""
        agents = self._agents()
        target = agents.get(target_id) if agents is not None else None
        if target is None:
            raise SubagentError("TARGET_NOT_FOUND", f"no live agent {target_id!r}")
        adjacent = (
            agents.is_owned_by(target_id, sender)
            or agents.owner_of(getattr(sender, "id", "")) is target
        )
        if not adjacent:
            raise SubagentError(UNAUTHORIZED, "only adjacent parent/child agents may send messages")
        message_id = uuid.uuid4().hex
        message = create_agent_message(sender, content)
        target.steer(message)
        return message_id

    def interrupt(self, target_id: str, *, requester: Any) -> None:
        """请求中断目标当前轮次（保留 inbox）；只允许祖先发出。"""
        agents = self._agents()
        target = agents.get(target_id) if agents is not None else None
        if target is None:
            raise SubagentError("TARGET_NOT_FOUND", f"no live agent {target_id!r}")
        # 权限：requester 必须是 target 的祖先（沿 owner 链上溯）
        cur = agents.owner_of(target_id)
        allowed = False
        seen: set[str] = set()
        while cur is not None and getattr(cur, "id", None) and cur.id not in seen:
            if cur is requester:
                allowed = True
                break
            seen.add(cur.id)
            cur = agents.owner_of(cur.id)
        if not allowed:
            raise SubagentError(UNAUTHORIZED, "only an ancestor agent may interrupt this agent")
        target.cancel({"kind": "parent"}, keep_inbox=True)


class _ContinuableReq:
    """轻量的 ContinuableCreateRequest（types 里的 dataclass 需要 parent 等字段）。"""

    def __init__(self, *, cwd: str, session_id: str, parent: Any, signal: Any) -> None:
        self.cwd = cwd
        self.session_id = session_id
        self.parent = parent
        self.signal = signal


def _reason_kind(data: Any) -> str:
    """从 TurnEndData 的 reason 取 kind（兼容 dataclass / dict / 字符串）。"""
    if data is None:
        return ""
    reason = getattr(data, "reason", None) if not isinstance(data, dict) else data.get("reason")
    if isinstance(reason, str):
        return reason
    if isinstance(reason, dict):
        return str(reason.get("kind") or "")
    return str(getattr(reason, "kind", "") or getattr(reason, "type", "") or "")


__all__ = [
    "SubagentManager",
    "DELEGATION_TOOL_NAMES",
    "SUBAGENT_DELEGATION_CONTEXT",
]
