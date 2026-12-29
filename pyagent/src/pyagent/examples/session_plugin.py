"""示例插件（M2 验证用）：session_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class SessionPlugin:
    name = "session"
    inject = ('kernel_ready',)

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 sessions 服务（M2 验证用）。"""
        ctx.provide("sessions", {'kind': 'in-memory'})


default = SessionPlugin()
