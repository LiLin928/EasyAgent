"""M3 会话服务插件：把 ``SessionsService`` 挂到 ``ctx.sessions``。

对应 dsh: packages/core/session 的插件入口（把 store 注册进 Cordis）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pyagent.session.service import SessionsService


class SessionPlugin:
    name = "session"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 SessionsService（ctx.sessions），可配置持久化根目录。"""
        cfg = config or {}
        root = cfg.get("root")
        if root is not None:
            root = Path(root)
        svc = SessionsService(ctx, root=root)
        # SessionsService 自带 ctx；通过 provide 注册（随 fiber 卸载自动注销）
        ctx.provide("sessions", svc)


default = SessionPlugin()
