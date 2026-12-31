"""进程内 spawn provider。

对应 dsh: packages/subagent/subagent-spawn-in-process。

- 全新子 agent：空对话开始，任务提示必须自足；
- 继承父级的工作目录、提供方/模型（可被 agent_options 覆盖）；
- 支持 depthLimit / agentOptions / outputSchema 能力。
"""

from __future__ import annotations

from typing import Any


class SpawnProvider:
    """全新进程内子级（空对话）。"""

    name: str = "spawn"
    capabilities: frozenset[str] = frozenset({"agent_options", "output_schema", "depth_limit"})
    inherits_parent_context: bool = False

    def __init__(self, name: str = "spawn") -> None:
        self.name = name

    async def prepare_continuable(self, request: Any) -> dict[str, Any]:
        """全新子级：不贡献 seed。"""
        return {}


__all__ = ["SpawnProvider"]
