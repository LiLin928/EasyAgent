"""工具执行流水线（八段）。

对应 dsh: docs/tool-execution-pipeline.md +
packages/core/tools/src/index.ts。

八段顺序即语义，不可调换：

1. 分类           execution_mode(exec) → parallel | exclusive
2. 记录 tool/call 先记录再执行（失败时才有可引用的 call_seq）
3. tools/pre-execute（waterfall）→ allow | deny | cancel | ask
                  ask → ctx.approval 一次性审批（缺失/取消/拒绝/抛错 → 一律 deny）
4. 单调守卫       只能 deny 或弃权；不能推翻 deny；顺序不可重排
5. tools/execute（around）超时/重试/指标；只能换 signal（注册表重新融合原 signal）
6. 工具体 execute()
7. project_content → tools/post-execute（accept | block + additionalContexts）
8. 规范化 → finalize_content → tools/result
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from pyagent.kernel.events import event_registry
from pyagent.kernel.scope import ScopeKey

from .types import (
    Accept,
    Allow,
    Ask,
    Block,
    Cancel,
    Deny,
    GuardAbstain,
    GuardDeny,
    PostExecuteResult,
    ToolDefinition,
    ToolOutcome,
    ToolRunContext,
    new_execution_token,
)

logger = logging.getLogger(__name__)

# 注册事件名（供 ctx.on / ctx.waterfall 用）
event_registry.register("tools/pre-execute", None)
event_registry.register("tools/execute", None)
event_registry.register("tools/post-execute", None)
event_registry.register("tools/result", None)


class Guard:
    """一个单调守卫：只能 deny 或弃权。"""

    def __init__(self, fn: Callable[["ToolExecution"], Awaitable[Any] | Any],
                 *, scope: ScopeKey | None = None) -> None:
        """构造一个单调守卫（函数 + 作用域）。"""
        self.fn = fn
        self.scope = scope


@dataclass
class ToolExecution:
    """一次工具执行的运行时对象（贯穿流水线，传给各段监听者）。"""

    definition: ToolDefinition
    args: Any
    run_ctx: ToolRunContext
    tool_name: str

    @property
    def call_id(self) -> str:
        """本次执行的调用 id。"""
        return self.run_ctx.call_id

    @property
    def signal(self) -> Any:
        """本次执行的取消令牌。"""
        return self.run_ctx.signal

    def with_signal(self, signal: Any) -> "ToolExecution":
        """返回替换了 signal 的新 ToolExecution。"""
        return ToolExecution(
            definition=self.definition,
            args=self.args,
            run_ctx=self.run_ctx.with_signal(signal),
            tool_name=self.tool_name,
        )


class Pipeline:
    """八段式执行流水线（对应 dsh 的执行流水线）。"""

    def __init__(self, ctx: Any, registry: Any) -> None:
        """初始化流水线（持有 ctx 与工具注册表）。"""
        self._ctx = ctx
        self._registry = registry
        # 守卫：按注册顺序（global 先，scope 链后）
        self._guards: list[Guard] = []

    # ------------------------------------------------------------------ 守卫

    def guard(self, fn: Callable[[ToolExecution], Awaitable[Any] | Any]) -> Callable[[], None]:
        """注册一个单调守卫；返回 disposer。"""
        guard = Guard(fn, scope=getattr(self._ctx, "_scope_key", None))

        def execute() -> Callable[[], None]:
            """execute：把守卫加入列表。"""
            self._guards.append(guard)

            def dispose() -> None:
                """dispose：从列表移除该守卫。"""
                try:
                    self._guards.remove(guard)
                except ValueError:
                    pass

            return dispose

        return self._ctx.effect(execute, "tools.guard")

    def _guards_in_order(self) -> list[Guard]:
        """global 先，scope 链后（这里只按注册序 + scope 排序）。"""
        globals_ = [g for g in self._guards if g.scope is None]
        scoped = [g for g in self._guards if g.scope is not None]
        return globals_ + scoped

    # ------------------------------------------------------------------ 执行

    async def execute(self, definition: ToolDefinition, args: Any,
                      run_ctx: ToolRunContext,
                      *, scope: ScopeKey | None = None,
                      mode: str | None = None) -> ToolOutcome:
        """跑完整八段流水线，返回规范化结果。

        原则：**工具失败是"结果"，不是"异常"**。唯一例外是调度器故障
        （但那不属于本函数职责）。
        """
        exec_ = ToolExecution(definition=definition, args=args,
                              run_ctx=run_ctx, tool_name=definition.name)
        call_id = run_ctx.call_id
        name = definition.name

        try:
            # ---- 1. 分类：execution_mode ----
            # 若外层已分类（ToolsService.execute 先分类再记 tool/call），复用不再重复调用
            if mode is None:
                mode = self.execution_mode(exec_)

            # ---- 2. 记录 tool/call（由调用方/agent 负责：run_calls 调度时记）----

            # ---- 3. tools/pre-execute（waterfall） ----
            decision = await self._pre_execute(exec_)

            if decision.kind == "ask":
                outcome = await self._ask_approval(exec_, decision)
                if outcome != "allow":
                    return self._denied(call_id, name, outcome)
            elif decision.kind == "deny":
                return self._denied(call_id, name, "deny", decision.reason)
            elif decision.kind == "cancel":
                return self._denied(call_id, name, "cancel", decision.reason)
            # allow → 继续

            # ---- 4. 单调守卫 ----
            guard_result = await self._run_guards(exec_)
            if guard_result is not None:
                return self._denied(call_id, name, "deny", guard_result)

            # ---- 5. tools/execute（around）+ 6. 工具体 ----
            result_value = await self._execute_around(exec_)

            # ---- 7. project_content → tools/post-execute ----
            content = None
            if definition.project_content is not None:
                try:
                    content = definition.project_content(run_ctx, result_value)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("project_content failed for %s: %s", name, exc)
                    content = None

            post = await self._post_execute(exec_, result_value, content)
            block_it = post is not None and post.kind == "block"

            # ---- 8. 规范化 → finalize_content → tools/result ----
            content_blocks = self._normalize_content(
                definition, run_ctx, result_value, content, block_it)

            if definition.finalize_content is not None:
                try:
                    fin = definition.finalize_content(run_ctx, result_value)
                    if fin is not None:
                        content_blocks = fin
                except Exception as exc:  # noqa: BLE001
                    # finalize_content 必须纯不抛 —— 若抛了记录但不阻断
                    logger.error("finalize_content must be pure and never raise (%s): %s",
                                 name, exc)

            self._emit_tools_result(call_id, name, result_value, content_blocks, is_error=False)

            return ToolOutcome(
                call_id=call_id,
                name=name,
                value=result_value,
                content=content_blocks,
                is_error=False,
                additional_contexts=list(post.additional_contexts) if post else [],
            )
        except Exception as exc:  # noqa: BLE001
            # 统一原则：工具失败是"结果"，不是"异常"
            logger.warning("tool %s failed: %s", name, exc)
            err_content = [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}]
            self._emit_tools_result(call_id, name, None, err_content, is_error=True)
            return ToolOutcome(
                call_id=call_id,
                name=name,
                value=None,
                content=err_content,
                is_error=True,
            )

    # ------------------------------------------------------------------ 1. 分类

    def execution_mode(self, exec_: ToolExecution) -> str:
        """并发分类：parallel | exclusive。默认 exclusive（失败方向正确）。"""
        defn = exec_.definition
        if defn.is_concurrency_safe is None:
            return "exclusive"
        try:
            safe = defn.is_concurrency_safe(exec_.args)
        except Exception:
            return "exclusive"     # 抛错 = 独占
        return "parallel" if safe is True else "exclusive"

    # ------------------------------------------------------------------ 3. pre-execute

    async def _pre_execute(self, exec_: ToolExecution) -> Any:
        """tools/pre-execute waterfall：默认 allow；监听者可返回决策或调 next()。"""
        events = self._ctx.events
        listeners = events.listeners_of("tools/pre-execute")
        index = -1

        async def nxt() -> Any:
            """waterfall 的 next 链：监听者 → 默认 Allow。"""
            nonlocal index
            index += 1
            if index < len(listeners):
                cb = listeners[index]
                result = cb(exec_, nxt)
                if hasattr(result, "__await__"):
                    result = await result
                return result
            return Allow()          # 默认 continuation

        result = await nxt()
        if result is None:
            return Allow()
        return result

    async def _ask_approval(self, exec_: ToolExecution, decision: Ask) -> str:
        """ask → ctx.approval 一次性审批；缺失/取消/拒绝/抛错 → 一律 deny（fail-closed）。"""
        approval = self._ctx.try_resolve("approval")
        if approval is None:
            return "deny"           # fail-closed：没有审批服务 → 拒绝

        try:
            req = self._make_approval_request(decision.subject, decision.reason, exec_)
            session_id = getattr(
                getattr(getattr(exec_, "run_ctx", None), "session", None), "id", None)
            try:
                outcome = approval.request(req, session_id=session_id)
            except TypeError:
                # 兼容旧的一参 fake/实现
                outcome = approval.request(req)
            if hasattr(outcome, "__await__"):
                outcome = await outcome
        except Exception as exc:  # noqa: BLE001
            logger.warning("approval request failed: %s", exc)
            return "deny"

        if outcome == "allowed-once":
            return "allow"
        return "deny"

    def _make_approval_request(self, subject: str, reason: str,
                               exec_: ToolExecution) -> Any:
        """构造审批请求（approval 模块未就绪时用 least duck 对象）。"""
        agent_id = getattr(getattr(exec_, "run_ctx", None), "agent", None)
        agent_id = getattr(agent_id, "id", None)
        try:
            from pyagent.approval.types import ApprovalRequest
            return ApprovalRequest(subject=subject, reason=reason,
                                   call_id=exec_.call_id, agent_id=agent_id)
        except Exception:
            # approval 模块尚未实现时的最小 duck 对象
            from types import SimpleNamespace
            return SimpleNamespace(subject=subject, reason=reason,
                                   call_id=exec_.call_id, agent_id=agent_id)

    # ------------------------------------------------------------------ 4. 单调守卫

    async def _run_guards(self, exec_: ToolExecution) -> str | None:
        """单调守卫：只能 deny 或弃权 → 返回 deny reason（None 表示全部弃权）。

        规则：**不能推翻 deny**；**顺序不可重排**（按 _guards_in_order）。
        """
        for guard in self._guards_in_order():
            try:
                result = guard.fn(exec_)
                if hasattr(result, "__await__"):
                    result = await result
            except Exception:  # noqa: BLE001
                # 守卫抛错 → 视为 deny（保守）
                return f"guard error: {type(guard.fn).__name__}"
            if result is None:
                continue
            kind = getattr(result, "kind", None)
            if kind == "deny":
                return getattr(result, "reason", "denied by guard")
            # abstain → 继续
        return None

    # ------------------------------------------------------------------ 5. tools/execute（around）

    async def _execute_around(self, exec_: ToolExecution) -> Any:
        """tools/execute waterfall（around dispatch）：超时/重试/指标；最后调工具体。

        约定：中间件可以换 signal，但注册表会**重新融合**原调用者的 signal
        （防止中间件切断用户取消）。
        """
        events = self._ctx.events
        listeners = events.listeners_of("tools/execute")
        index = -1

        async def nxt(e: Any = None) -> Any:
            """tools/execute 的 next 链（around）：最后调工具体。"""
            nonlocal index
            index += 1
            current = e if e is not None else exec_
            if index < len(listeners):
                cb = listeners[index]
                result = cb(current, nxt)
                if hasattr(result, "__await__"):
                    result = await result
                return result
            # 终末：调工具体
            out = current.definition.execute(current.args, current.run_ctx)
            if hasattr(out, "__await__"):
                out = await out
            return out

        return await nxt(exec_)

    # ------------------------------------------------------------------ 7. post-execute

    async def _post_execute(self, exec_: ToolExecution, result_value: Any,
                            content: list[Any] | None) -> PostExecuteResult | None:
        """tools/post-execute waterfall：各监听者可返回 accept / block 并附带 additionalContexts。"""
        events = self._ctx.events
        listeners = events.listeners_of("tools/post-execute")
        index = -1

        async def nxt() -> Any:
            """tools/post-execute 的 next 链：监听者 → 默认 accept。"""
            nonlocal index
            index += 1
            if index < len(listeners):
                cb = listeners[index]
                r = cb(exec_, result_value, content, nxt)
                if hasattr(r, "__await__"):
                    r = await r
                return r
            return PostExecuteResult()

        result = await nxt()
        if result is not None and not isinstance(result, PostExecuteResult):
            # 监听者返回了 Accept/Block 之类 → 规范化为 PostExecuteResult
            kind = getattr(result, "kind", "accept")
            return PostExecuteResult(kind=kind)
        return result

    # ------------------------------------------------------------------ 8. 规范化 + emit

    def _normalize_content(self, definition: ToolDefinition, run_ctx: ToolRunContext,
                           value: Any, content: list[Any] | None,
                           block_it: bool) -> list[Any]:
        """把结果规范化为 content 块。"""
        if content is not None:
            return content
        if block_it:
            return [{"type": "text", "text": "blocked by policy"}]
        if value is None:
            return []
        try:
            rendered = definition.output.render(run_ctx, value) if definition.output else None
            if rendered is not None:
                return list(rendered)
        except Exception as exc:  # noqa: BLE001
            logger.warning("output.render failed for %s: %s", definition.name, exc)
        # 回退：把值转成文本
        return [{"type": "text", "text": str(value)}]

    def _emit_tools_result(self, call_id: str, name: str, value: Any,
                           content: list[Any], *, is_error: bool) -> None:
        """tools/result：同步通知（冻结权威结果）。"""
        try:
            self._ctx.events.emit("tools/result", {
                "call_id": call_id, "name": name, "value": value,
                "content": content, "is_error": is_error,
            })
        except Exception as exc:  # noqa: BLE001
            logger.warning("tools/result listener failed: %s", exc)

    # ------------------------------------------------------------------ 拒绝结果

    def _denied(self, call_id: str, name: str, reason: str,
                detail: str = "") -> ToolOutcome:
        """构造拒绝结果（is_error）并 emit tools/result。"""
        text = f"{reason}: {detail}" if detail else reason
        content = [{"type": "text", "text": text}]
        self._emit_tools_result(call_id, name, None, content, is_error=True)
        return ToolOutcome(call_id=call_id, name=name, value=None,
                           content=content, is_error=True)
