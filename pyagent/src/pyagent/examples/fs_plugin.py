"""示例插件（M2 验证用）：fs_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class FsPlugin:
    name = "fs"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 fs 服务（M2 验证用）。"""
        ctx.provide("fs", {})


default = FsPlugin()
