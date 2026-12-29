"""SystemPromptService —— ``ctx.system_prompt``。

对应 dsh: packages/core/system-prompt/src/index.ts。

四类可注册物（全部 scope 感知，**scoped 同名遮蔽 global**）：
- ``section(PromptSection)`` —— 静态/动态段落
- ``context(ContextSection)`` —— 运行时上下文（以 user 角色快照落地）
- ``tools(provider)`` —— 工具提供者 → ToolProviderResult(schemas, known_names)
- ``variable(name, provider)`` —— ``{{var}}`` 插值

核心概念：**系统提示是历史节点（surface node 0），不是请求字段**。
``reconcile_system(session, text)`` 负责把它同步进会话日志：
- 文本相同 → **不追加任何事件**（缓存前缀完好）
- 文本变化 → 以 ``SurfaceReplace(0, 0)`` 追加 ``system/message``（原地替换节点 0）
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from pyagent.kernel.events import event_registry

from .assembler import (
    check_complete,
    join_context_sections,
    render,
    render_context,
    sort_sections,
)
from .types import (
    CONTEXT_ORDERS,
    SECTION_ORDERS,
    ContextSection,
    MultipleCompleteSectionsError,
    PromptAssembly,
    PromptContext,
    PromptSection,
    ToolProviderResult,
)

logger = logging.getLogger(__name__)

# 事件名（供外部监听）
event_registry.register("system-prompt/assemble", None)


class SystemPromptService:
    """系统提示服务（挂在 ``ctx.system_prompt`` 上）。"""

    def __init__(self, ctx: Any) -> None:
        """初始化系统提示服务（四类注册表 + scope 层）。"""
        self.ctx = ctx
        # 四类注册表的 global 层
        self._global_sections: dict[str, PromptSection] = {}
        self._global_contexts: dict[str, ContextSection] = {}
        self._global_tool_providers: list[Callable[..., Any]] = []
        self._global_variables: dict[str, Callable[..., str]] = {}
        # scope 层（scope key → 表的拷贝）
        self._scope_sections: dict[Any, dict[str, PromptSection]] = {}
        self._scope_contexts: dict[Any, dict[str, ContextSection]] = {}
        self._scope_tools: dict[Any, list[Callable[..., Any]]] = {}
        self._scope_variables: dict[Any, dict[str, Callable[..., str]]] = {}
        # 上次渲染（用于 reconcile 的文本对比）
        self._last_rendered: str | None = None

    # ------------------------------------------------------------------ 注册（四类）

    def section(self, section: PromptSection, *,
                scope: Any = None) -> Callable[[], None]:
        """注册一个段落（返回 disposer）。"""
        target = self._global_sections if scope is None else \
            self._scope_sections.setdefault(scope, {})

        def execute() -> Callable[[], None]:
            """execute：把段落注册到目标表并返回注销 disposer。"""
            target[section.name] = section

            def dispose() -> None:
                """dispose：从目标表移除该项注册（若仍是它）。"""
                if target.get(section.name) is section:
                    target.pop(section.name, None)

            return dispose

        return self.ctx.effect(execute, f"system_prompt.section({section.name})")

    def context(self, context: ContextSection, *,
                scope: Any = None) -> Callable[[], None]:
        """注册一个运行时上下文段（返回 disposer）。"""
        target = self._global_contexts if scope is None else \
            self._scope_contexts.setdefault(scope, {})

        def execute() -> Callable[[], None]:
            """execute：把上下文段注册到目标表。"""
            target[context.name] = context

            def dispose() -> None:
                """dispose：从目标表移除该项注册（若仍是它）。"""
                if target.get(context.name) is context:
                    target.pop(context.name, None)

            return dispose

        return self.ctx.effect(execute, f"system_prompt.context({context.name})")

    def tools(self, provider: Callable[..., Any], *,
              scope: Any = None) -> Callable[[], None]:
        """注册一个工具提供者（返回 disposer）。

        provider 接收 PromptContext（或无参），返回 ToolProviderResult。
        """
        target = self._global_tool_providers if scope is None else \
            self._scope_tools.setdefault(scope, [])

        def execute() -> Callable[[], None]:
            """execute：把工具提供者加入列表。"""
            target.append(provider)

            def dispose() -> None:
                """dispose：从目标表移除该项注册（若仍是它）。"""
                try:
                    target.remove(provider)
                except ValueError:
                    pass

            return dispose

        return self.ctx.effect(execute, "system_prompt.tools")

    def variable(self, name: str, provider: Callable[..., str], *,
                 scope: Any = None) -> Callable[[], None]:
        """注册一个变量提供者（``{{name}}`` 插值用）。"""
        if not name or not name[0].islower():
            raise ValueError(f"variable name must match [a-z][a-z0-9_]*: {name!r}")
        target = self._global_variables if scope is None else \
            self._scope_variables.setdefault(scope, {})

        def execute() -> Callable[[], None]:
            """execute：把变量提供者写入目标表。"""
            target[name] = provider

            def dispose() -> None:
                """dispose：从目标表移除该项注册（若仍是它）。"""
                if target.get(name) is provider:
                    target.pop(name, None)

            return dispose

        return self.ctx.effect(execute, f"system_prompt.variable({name})")

    # ------------------------------------------------------------------ 装配

    def _resolve_scope(self, scope: Any) -> Any:
        # 允许传 Agent（取 agent.ctx._scope_key 或 agent 自身作 key）
        """归一化 scope 参数（直接透传）。"""
        return scope

    def _collect_sections(self, scope: Any) -> list[PromptSection]:
        """收集段落（scoped 同名遮蔽 global）。"""
        merged = dict(self._global_sections)
        if scope is not None:
            # scoped 同名遮蔽 global
            merged.update(self._scope_sections.get(scope, {}))
        return list(merged.values())

    def _collect_contexts(self, scope: Any) -> list[ContextSection]:
        """收集上下文段（scoped 遮蔽 global）。"""
        merged = dict(self._global_contexts)
        if scope is not None:
            merged.update(self._scope_contexts.get(scope, {}))
        return list(merged.values())

    def _collect_tools(self, scope: Any) -> list[Callable[..., Any]]:
        """收集工具提供者（global + scoped）。"""
        out = list(self._global_tool_providers)
        if scope is not None:
            out.extend(self._scope_tools.get(scope, ()))
        return out

    def _collect_variables(self, scope: Any) -> dict[str, Callable[..., str]]:
        """收集变量提供者（scoped 遮蔽 global）。"""
        merged = dict(self._global_variables)
        if scope is not None:
            merged.update(self._scope_variables.get(scope, {}))
        return merged

    def assemble(self, prompt_ctx: PromptContext | None = None, *,
                 scope: Any = None) -> PromptAssembly:
        """收集并装配（未插值），返回 PromptAssembly。"""
        ctx = prompt_ctx or PromptContext()
        sections = tuple(self._collect_sections(scope))
        contexts = tuple(self._collect_contexts(scope))
        # 变量：从 provider 求值
        variables: dict[str, str] = {}
        for name, provider in self._collect_variables(scope).items():
            try:
                variables[name] = provider(ctx) if _takes_arg(provider) else provider()
            except Exception as exc:  # noqa: BLE001
                logger.warning("prompt variable %r provider failed: %s", name, exc)
        # 工具 schema
        schemas: list[Any] = []
        known: list[str] = []
        known_set: set[str] = set()
        for provider in self._collect_tools(scope):
            try:
                result = provider(ctx) if _takes_arg(provider) else provider()
            except Exception as exc:  # noqa: BLE001
                logger.warning("tool provider failed: %s", exc)
                continue
            if isinstance(result, ToolProviderResult):
                schemas.extend(result.schemas)
                for n in result.known_names:
                    if n not in known_set:
                        known_set.add(n)
                        known.append(n)
        # complete 检查在 render 时做（此处只排序）
        ordered = sort_sections(sections)
        complete_idx = check_complete(ordered)   # 两个 complete → 抛 MultipleCompleteSectionsError
        return PromptAssembly(
            sections=tuple(ordered),
            contexts=contexts,
            tools=ToolProviderResult(schemas=tuple(schemas), known_names=tuple(known)),
            variables=variables,
            complete_index=complete_idx,
        )

    def render(self, assembly: PromptAssembly,
               prompt_ctx: PromptContext | None = None) -> str:
        """渲染 PromptAssembly 为系统提示文本。"""
        return render(assembly, prompt_ctx)

    def refresh_context(self, assembly: PromptAssembly,
                        prompt_ctx: PromptContext) -> str:
        """只重算 runtime context（不重跑 sections/tools/variables）。"""
        return join_context_sections([render_context(assembly.contexts, prompt_ctx)])

    # ------------------------------------------------------------------ 与 session 协调（节点 0）

    def reconcile_system(self, session: Any, text: str | None = None, *,
                         prompt_ctx: PromptContext | None = None,
                         scope: Any = None) -> bool:
        """把系统提示同步为会话历史的**节点 0**。

        返回是否追加了新事件。

        - ``text`` 省略时：assemble + render 得到
        - 文本与**当前节点 0** 相同 → **不追加任何事件**（缓存前缀完好）
        - 文本变化 → append('system/message', ..., surface_op=SurfaceReplace(0,0))
        """
        if text is None:
            assembly = self.assemble(prompt_ctx, scope=scope)
            text = self.render(assembly, prompt_ctx)

        current = _current_node0_text(session)
        if current == text:
            return False

        from pyagent.llm import SystemMessage, TextBlock
        from pyagent.session.types import SystemMessageData, SurfaceReplace

        msg = SystemMessage(content=(TextBlock(text=text),)) if text else SystemMessage(content=())
        # 节点 0 已存在或首次：都通过 SurfaceReplace(0,0) 追加（替换/占位节点 0）
        session.append(
            "system/message",
            SystemMessageData(turn=0, step=0, message=msg),
            surface_op=SurfaceReplace(start_seq=0, end_seq=0),
        )
        return True


def _current_node0_text(session: Any) -> str | None:
    """读取 session 当前 surface 节点 0 的文本（若无则 None）。

    节点 0 由 nodes 表给出（第一个 surface 事件的 seq）；对应事件是 system/message。
    """
    nodes = getattr(getattr(session, "surface", None), "nodes", None)
    if not nodes:
        return None
    seq0 = nodes[0]
    log = getattr(session, "log", None) or []
    for ev in log:
        if getattr(ev, "seq", None) == seq0 and getattr(ev, "type", None) == "system/message":
            msg = getattr(ev.data, "message", None)
            content = getattr(msg, "content", None) or ()
            texts = [getattr(b, "text", "") for b in content if getattr(b, "type", "") == "text"]
            return "\n".join(texts) if texts else ""
    return None


def _takes_arg(fn: Callable[..., Any]) -> bool:
    """判断 provider 是否接收一个参数（PromptContext）。"""
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = [p for p in sig.parameters.values()
              if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return len(params) >= 1
