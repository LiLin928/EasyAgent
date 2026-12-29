"""WebServerService —— ``ctx.web_server``。

对应 dsh: packages/host/webserver。

- 回环限制：只允许 127.0.0.1 / localhost（**拒绝 0.0.0.0**）
- ``route()`` 注册路由（注册即 effect）
- ``start()`` 起 uvicorn；``stop()`` 停
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .app import create_app
from .runtime import WebRuntime

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


@dataclass(frozen=True)
class WebServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    agent_id: str | None = None
    web_dist: str | None = None


class WebServerService:
    """Web 服务（挂在 ``ctx.web_server`` 上）。"""

    def __init__(self, ctx: Any, config: WebServerConfig) -> None:
        # 回环限制：拒绝非本地地址（配置/启动前检查）
        """初始化 Web 服务（含回环限制：拒绝非本地 host）。"""
        if config.host not in LOOPBACK_HOSTS:
            raise ValueError(
                f"pyagent only serves on loopback; refusing to bind {config.host}"
            )
        self.ctx = ctx
        self.config = config
        self.runtime = WebRuntime(ctx, agent_id=config.agent_id)
        self._routes: list[Any] = []
        self._app: Any = None
        self._server: Any = None
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------ 路由

    def route(self, method: str, path: str, handler: Callable[..., Any]) -> Callable[[], None]:
        """注册路由；返回 disposer（注册即 effect）。"""
        entry = (method, path, handler)

        def execute() -> Callable[[], None]:
            """execute：把路由加入列表。"""
            self._routes.append(entry)

            def dispose() -> None:
                """dispose：从列表移除该路由。"""
                try:
                    self._routes.remove(entry)
                except ValueError:
                    pass

            return dispose

        return self.ctx.effect(execute, f"route({method} {path})")

    # ------------------------------------------------------------------ 应用

    def create_app(self) -> Any:
        """惰性创建 FastAPI 应用（绑定运行时与 dist）。"""
        if self._app is None:
            self._app = create_app(self.ctx, self.runtime,
                                   web_dist=self.config.web_dist)
        return self._app

    async def start(self) -> str:
        """启动 uvicorn（后台任务）；返回 URL。"""
        import uvicorn

        app = self.create_app()
        config = uvicorn.Config(app, host=self.config.host, port=self.config.port,
                                log_level="warning")
        server = uvicorn.Server(config)
        self._server = server
        loop = asyncio.get_running_loop()

        async def _serve() -> None:
            """uvicorn serve 包装：吞掉退出时重放的 SIGINT（→ KeyboardInterrupt）。"""
            try:
                await server.serve()
            except KeyboardInterrupt:
                pass

        self._task = loop.create_task(_serve())
        return f"http://{self.config.host}:{self.config.port}"

    async def stop(self) -> None:
        """停止 uvicorn 服务。"""
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await self._task
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass    # uvicorn capture_signals 退出时会 raise_signal(SIGINT)
            except Exception:  # noqa: BLE001
                pass
            self._task = None
