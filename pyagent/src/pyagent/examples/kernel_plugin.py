"""示例插件（M2 验证用）：kernel_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class KernelPlugin:
    name = "kernel"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 kernel_ready 服务（M2 验证用）。"""
        ctx.provide("kernel_ready", True)


default = KernelPlugin()
