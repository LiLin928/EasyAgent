"""示例插件（M2 验证用）：web_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class WebPlugin:
    name = "web"
    inject = ('web_server',)

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 web_ui 服务（M2 验证用）。"""
        ctx.provide("web_ui", {'dist': (config or {}).get('dist')})


default = WebPlugin()
