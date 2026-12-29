"""M4 llm 服务插件：把 ``LlmService`` 挂到 ``ctx.llm``。

对应 dsh: packages/llm/llm 的插件入口。
"""

from __future__ import annotations

from typing import Any

from .deepseek import DeepSeekAdapter
from .service import LlmService


class LlmPlugin:
    name = "llm"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 LlmService（ctx.llm）并按配置注册 DeepSeek 适配器。"""
        cfg = config or {}
        svc = LlmService(ctx)
        ctx.provide("llm", svc)
        # 注册 DeepSeek 适配器（如果配置了 provider）
        provider = cfg.get("provider")
        if provider in (None, "deepseek"):
            adapter = DeepSeekAdapter(
                api_key=cfg.get("api_key"),
                base_url=cfg.get("base_url"),
            )
            svc.register_adapter(adapter.providers, adapter)


default = LlmPlugin()
