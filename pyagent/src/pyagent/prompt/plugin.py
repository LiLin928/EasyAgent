"""M8 prompt 服务插件：把 ``SystemPromptService`` 挂到 ``ctx.system_prompt``。

对应 dsh: packages/core/system-prompt 的插件入口。
"""

from __future__ import annotations

from typing import Any

from .service import SystemPromptService
from .types import PromptSection


class PromptPlugin:
    name = "prompt"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 SystemPromptService（ctx.system_prompt），加默认段落与工具提供者。"""
        svc = SystemPromptService(ctx)
        ctx.provide("system_prompt", svc)

        # 默认基础设施段落（可被 scoped 遮蔽；也可被 complete 段独占替换）
        svc.section(PromptSection(
            name="harness_identity",
            order=-1000,
            text="You are a helpful AI assistant.",
        ))

        # 工具提供者：从 ctx.tools 取 schema
        def _provide_tools(prompt_ctx: Any = None):
            """工具提供者：从 ctx.tools 取 schema 与全名集。"""
            from .types import ToolProviderResult
            tools = ctx.try_resolve("tools")
            if tools is None:
                return ToolProviderResult()
            scope = None
            agent = getattr(prompt_ctx, "agent", None) if prompt_ctx is not None else None
            if agent is not None:
                scope = agent
            schemas = tuple(tools.schemas(scope)) if scope is not None else tuple(tools.schemas())
            return ToolProviderResult(schemas=schemas, known_names=tools.all_names())

        svc.tools(_provide_tools)


default = PromptPlugin()
