"""示例插件（M2 验证用）：approval_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class ApprovalPlugin:
    name = "approval"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 approval 服务（M2 验证用）。"""
        ctx.provide("approval", {'policy': (config or {}).get('policy', 'ask')})


default = ApprovalPlugin()
