"""M9 server 插件：把 ``WebServerService`` 挂到 ``ctx.web_server``。

对应 dsh: packages/web-app 的插件入口（web bundle）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .service import WebServerConfig, WebServerService


class ServerPlugin:
    name = "server"
    inject = ("sessions", "agents")

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 WebServerService（ctx.web_server），默认指向项目内 web/dist。"""
        cfg = config or {}
        web_dist = cfg.get("web_dist")
        if web_dist is None:
            # 默认：pyagent/web/dist（相对项目根）
            here = Path(__file__).resolve().parent
            candidate = here.parent.parent.parent / "web" / "dist"
            web_dist = str(candidate)
        svc = WebServerService(ctx, WebServerConfig(
            host=cfg.get("host", "127.0.0.1"),
            port=int(cfg.get("port", 8000)),
            agent_id=cfg.get("agent_id"),
            web_dist=web_dist,
        ))
        ctx.provide("web_server", svc)


default = ServerPlugin()
