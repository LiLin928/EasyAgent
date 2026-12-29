"""M5 tools 服务插件：把 ``ToolsService`` 挂到 ``ctx.tools``。

对应 dsh: packages/core/tools 的插件入口。
"""

from __future__ import annotations

from typing import Any

from .builtin import register_builtin_tools
from .service import ToolsService


class ToolsPlugin:
    name = "tools"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 ToolsService（ctx.tools）并注册五个内置工具。"""
        svc = ToolsService(ctx)
        ctx.provide("tools", svc)
        register_builtin_tools(svc)


default = ToolsPlugin()
