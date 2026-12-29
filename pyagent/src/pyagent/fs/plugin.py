"""M7 fs 服务插件：把 ``LocalFsService``/``SandboxFsService`` 挂到 ``ctx.fs``。

对应 dsh: packages/fs/fs + fs-local/fs-sandbox 的插件入口。
"""

from __future__ import annotations

from typing import Any

from .service import LocalFsService, SandboxFsService


class FsPlugin:
    name = "fs"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 fs 服务（sandbox=true 时用 SandboxFsService，否则 LocalFsService）。"""
        cfg = config or {}
        if cfg.get("sandbox", False):
            svc: Any = SandboxFsService(ctx)
        else:
            svc = LocalFsService(ctx)
        ctx.provide("fs", svc)


default = FsPlugin()
