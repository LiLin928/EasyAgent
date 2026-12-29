"""示例插件（M2 验证用）：server_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class ServerPlugin:
    name = "server"
    inject = ('sessions', 'agents')

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 web_server 服务（M2 验证用）。"""
        ctx.provide("web_server", {'host': (config or {}).get('host', '127.0.0.1')})


default = ServerPlugin()
