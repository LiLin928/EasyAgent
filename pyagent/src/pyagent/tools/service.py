"""ToolsService —— ``ctx.tools`` + scoped_view。

对应 dsh: packages/core/tools/src/index.ts ``ToolsService``。

- ``register(def)`` → 全局注册
- scoped context 的 ``ctx.tools`` 是 ``scoped_view(key)``（绑定 scope）
- ``restrict(allow=, deny=)`` 只在 scoped 可见
- ``schemas()`` 给模型的 schema（不含 timeout_ms）
- 流水线在 ``self.pipeline``
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from pyagent.kernel.scope import ScopeKey

from .pipeline import Pipeline
from .registry import ToolRegistry
from .types import ToolDefinition, ToolOutcome, ToolRunContext, new_call_id, new_execution_token

logger = logging.getLogger(__name__)


class ToolsService:
    """工具注册表 + 流水线（挂在 ``ctx.tools`` 上）。"""

    def __init__(self, ctx: Any) -> None:
        """初始化 ToolsService（注册表 + 流水线）。"""
        self.ctx = ctx
        self.registry = ToolRegistry(ctx)
        self.pipeline = Pipeline(ctx, self.registry)
        self._default_scope: ScopeKey | None = None

    # ------------------------------------------------------------------ scoped view

    def scoped_view(self, scope: ScopeKey, owner_ctx: Any = None) -> "ScopedToolsView":
        """返回绑定某 scope 的视图（由 Context._resolve 在 scoped context 上调用）。"""
        return ScopedToolsView(self, scope, owner_ctx)

    # ------------------------------------------------------------------ 注册 / 限制

    def register(self, definition: ToolDefinition,
                 *, scope: ScopeKey | None = None,
                 owner_ctx: Any = None) -> Callable[[], None]:
        """注册工具（全局）。"""
        return self.registry.register(definition, scope=scope, owner_ctx=owner_ctx)

    def restrict(self, *, scope: ScopeKey,
                 allow: list[str] | None = None,
                 deny: list[str] | None = None) -> Callable[[], None]:
        """限制某 scope 的继承面（allow/deny）。"""
        return self.registry.restrict(scope=scope, allow=allow, deny=deny)

    def guard(self, fn: Callable[..., Any]) -> Callable[[], None]:
        """注册一个单调守卫（只能 deny/弃权）。"""
        return self.pipeline.guard(fn)

    # ------------------------------------------------------------------ 查询

    def visible(self, scope: ScopeKey | None = None) -> dict[str, ToolDefinition]:
        """计算某 scope 的可见工具集。"""
        return self.registry.visible(scope)

    def schemas(self, scope: ScopeKey | None = None) -> list[dict[str, Any]]:
        """给模型的工具 schema 列表（不含 timeout_ms）。"""
        return self.registry.schemas(scope)

    def all_names(self) -> tuple[str, ...]:
        """restriction 之前的名字全集。"""
        return self.registry.all_names()

    def get(self, name: str, scope: ScopeKey | None = None) -> ToolDefinition | None:
        """按名字取可见工具定义。"""
        return self.registry.get(name, scope)

    # ------------------------------------------------------------------ 执行

    def execution_mode(self, definition: ToolDefinition, args: Any,
                       scope: ScopeKey | None = None) -> str:
        """分类并发模式（简化版，不依赖 exec 对象）。"""
        if definition.is_concurrency_safe is None:
            return "exclusive"
        try:
            return "parallel" if definition.is_concurrency_safe(args) is True else "exclusive"
        except Exception:
            return "exclusive"

    async def execute(self, name: str, args: Any, *,
                      call_id: str | None = None,
                      agent: Any = None,
                      signal: Any = None,
                      session: Any = None,
                      turn: int = 0, step: int = 0,
                      scope: ScopeKey | None = None,
                      runner: Callable[[Any], Any] | None = None) -> ToolOutcome:
        """按名字执行一个工具（走完整八段流水线）。

        **被 restrict 过滤掉的工具：与不存在无法区分（同一错误）。**
        """
        cid = call_id or new_call_id()
        definition = self.visible(scope).get(name)
        if definition is None:
            # 不在可见集：与"不存在"无法区分
            return ToolOutcome(
                call_id=cid, name=name, value=None,
                content=[{"type": "text", "text": f'tool "{name}" is not available'}],
                is_error=True,
            )
        run_ctx = ToolRunContext(
            call_id=cid,
            token=new_execution_token(cid),
            agent=agent,
            signal=signal,
            append=_make_append(session, turn, step),
            session=session,
            turn=turn,
            step=step,
            ctx=self.ctx,
        )
        # ---- 1. 分类（在记录 tool/call 之前做）----
        mode = self.execution_mode(definition, args, scope)
        # ---- 2. 记录 tool/call 事件（先记录再执行）—— 若给了 runner（agent 传入）
        if runner is not None:
            runner("tool/call", run_ctx, definition, args)
        return await self.pipeline.execute(definition, args, run_ctx,
                                            scope=scope, mode=mode)


class ScopedToolsView:
    """绑定某个 scope 的 ``ctx.tools`` 视图（scoped context 上解析得到）。"""

    def __init__(self, service: ToolsService, scope: ScopeKey,
                 owner_ctx: Any = None) -> None:
        """构造绑定 scope 的 tools 视图。"""
        self._service = service
        self._scope = scope
        self._ctx = owner_ctx

    # 委托给 service，但补上 scope
    def register(self, definition: ToolDefinition) -> Callable[[], None]:
        """在该 scope 注册工具。"""
        return self._service.register(definition, scope=self._scope,
                                      owner_ctx=self._ctx)

    def restrict(self, *, allow: list[str] | None = None,
                 deny: list[str] | None = None) -> Callable[[], None]:
        """限制该 scope 的继承面。"""
        return self._service.restrict(scope=self._scope, allow=allow, deny=deny)

    def guard(self, fn: Callable[..., Any]) -> Callable[[], None]:
        """注册守卫（委托 service）。"""
        return self._service.guard(fn)

    def visible(self) -> dict[str, ToolDefinition]:
        """该 scope 的可见工具集。"""
        return self._service.visible(self._scope)

    def schemas(self) -> list[dict[str, Any]]:
        """该 scope 的 schema 列表。"""
        return self._service.schemas(self._scope)

    def get(self, name: str) -> ToolDefinition | None:
        """该 scope 按名取工具。"""
        return self._service.get(name, self._scope)

    def execution_mode(self, definition: ToolDefinition, args: Any) -> str:
        """该 scope 下某工具的并发模式。"""
        return self._service.execution_mode(definition, args, self._scope)

    @property
    def pipeline(self) -> Pipeline:
        """底层流水线。"""
        return self._service.pipeline

    @property
    def scope(self) -> ScopeKey:
        """绑定的 scope key。"""
        return self._scope

    def all_names(self) -> tuple[str, ...]:
        """全名集（委托 service）。"""
        return self._service.all_names()


def _make_append(session: Any, turn: int, step: int) -> Callable[[str, Any], None] | None:
    """构造工具自有事件的 append 回调（session 为空则 None）。"""
    if session is None:
        return None

    def append(type_: str, data: Any) -> None:
        """把工具事件追加到 session。"""
        session.append(type_, data)

    return append
