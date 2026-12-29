"""示例插件（M2 验证用）：prompt_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class PromptPlugin:
    name = "prompt"
    inject = ('tools',)

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 system_prompt 服务（M2 验证用）。"""
        ctx.provide("system_prompt", {})


default = PromptPlugin()
