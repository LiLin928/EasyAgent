"""示例插件（M2 验证用）：agent_plugin。真正的实现见后续里程碑。"""

from __future__ import annotations

from typing import Any


class AgentPlugin:
    name = "agent"
    inject = ('sessions', 'llm', 'tools', 'system_prompt')

    def apply(self, ctx: Any, config: Any) -> None:
        """示例插件：提供占位的 agents 服务（M2 验证用）。"""
        ctx.provide("agents", {'maxParallel': (config or {}).get('maxParallelToolCalls', 4)})


default = AgentPlugin()
