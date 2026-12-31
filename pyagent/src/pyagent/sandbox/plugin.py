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
        # 快照开关（默认关闭）与资源上限配置（供 bash 工具读取）
        ctx.provide("sandbox_config", {
            "scrub_env": bool(cfg.get("scrub_env", True)),
            "max_memory_mb": int(cfg.get("max_memory_mb", 512)),
            "max_cpu_seconds": cfg.get("max_cpu_seconds"),
            "network": bool(cfg.get("network", False)),
            "snapshot": bool(cfg.get("snapshot", False)),
        })
        # 卸载时清理后端私有资源（如 win_acl 的私有 temp 目录）
        def _cleanup() -> None:
            for backend in svc.backends:
                cleanup = getattr(backend, "cleanup", None)
                if callable(cleanup):
                    try:
                        cleanup()
                    except Exception:  # noqa: BLE001
                        pass
        try:
            ctx.effect(lambda: _cleanup, "sandbox.cleanup")
        except Exception:  # noqa: BLE001
            pass


default = SandboxPlugin()
