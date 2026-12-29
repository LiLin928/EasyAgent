"""M7 sandbox 服务插件：把 ``SandboxService`` 挂到 ``ctx.sandbox``，
``SandboxPolicyService`` 挂到 ``ctx.sandbox_policy``。

对应 dsh: packages/sandbox/sandbox-local 的插件入口。
"""

from __future__ import annotations

from typing import Any

from .service import SandboxPolicyService, SandboxService


class SandboxPlugin:
    name = "sandbox"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 SandboxPolicyService 与 SandboxService。"""
        cfg = config or {}
        policy_svc = SandboxPolicyService(
            ctx, default_mode=cfg.get("mode", "workspace-write"))
        ctx.provide("sandbox_policy", policy_svc)
        svc = SandboxService(ctx)
        ctx.provide("sandbox", svc)


default = SandboxPlugin()
