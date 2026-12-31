"""SubagentPlugin —— 把子代理接入 kernel（base bundle 的 ``subagent`` 条目）。

注册内容（按里程碑逐步加）：
- ``ctx.subagents``（``SubagentService`` + ``SubagentManager``）；
- provider：spawn（M2）、fork（M5）；
- 模型工具：subagent（M3）、send_message / interrupt_agent / list_agents（M4）；
- 系统提示 guidance 段落（M3）。
"""

from __future__ import annotations

import logging
from typing import Any

from .manager import SubagentManager
from .service import SubagentService
from .spawn import SpawnProvider
from .types import DEFAULT_MAX_ACTIVE, DEFAULT_MAX_DEPTH

try:
    from .fork import ForkProvider
except Exception:  # noqa: BLE001
    ForkProvider = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class SubagentPlugin:
    name = "subagent"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 ``ctx.subagents``、管理器与（默认）spawn provider。"""
        # 确保事件名已注册（subagent/types.py 导入即注册）
        import pyagent.subagent.types  # noqa: F401
        import pyagent.agent.types  # noqa: F401

        cfg = config if isinstance(config, dict) else {}
        cfg = {
            "max_depth": cfg.get("max_depth", DEFAULT_MAX_DEPTH),
            "max_active_subagents": cfg.get("max_active_subagents", DEFAULT_MAX_ACTIVE),
        }
        svc = SubagentService(ctx, cfg)
        ctx.provide("subagents", svc)
        manager = SubagentManager(ctx, svc)
        svc._manager = manager

        # 默认 provider：spawn（全新进程内子级）与 fork（继承父级已完成轮次）
        svc.register_provider(SpawnProvider("spawn"))
        if ForkProvider is not None:
            svc.register_provider(ForkProvider("fork"))

        # 工具与 guidance 由子模块注册（M3 / M4 接入）
        try:
            from .tool import register_subagent_tools
            register_subagent_tools(ctx, svc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("subagent tools registration failed: %s", exc)


default = SubagentPlugin()
