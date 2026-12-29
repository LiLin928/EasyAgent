"""M7 approval 服务插件：把 ``ApprovalService`` 挂到 ``ctx.approval``。

对应 dsh: packages/interaction/user-approval 的插件入口。

除了 provide 服务，还注册 ``tools/pre-execute`` 监听者（gate）：
名字在 ``ask_tools`` 名单里的工具 → 返回 ``Ask``（走审批）；
不在名单 / 策略为 ``never`` → 交回默认 Allow（调 next）。
"""

from __future__ import annotations

from typing import Any

from .service import ApprovalService


class ApprovalPlugin:
    name = "approval"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 ApprovalService 到 ctx.approval 并应用配置策略 + gate。"""
        cfg = config or {}
        svc = ApprovalService(ctx)
        ctx.provide("approval", svc)
        policy = cfg.get("policy")
        if policy in ("ask", "never"):
            svc.set_policy(None, policy)

        ask_tools = set(cfg.get("ask_tools") or [])

        async def gate(exec_: Any, nxt: Any) -> Any:
            """tools/pre-execute waterfall：名单内工具 → Ask；否则交给默认 Allow。"""
            if ask_tools:
                sid = getattr(getattr(exec_, "run_ctx", None), "session", None)
                sid = getattr(sid, "id", None)
                if sid is not None and svc.get_policy(sid) == "never":
                    return await nxt()
                name = getattr(exec_, "tool_name", None)
                if name in ask_tools:
                    from pyagent.tools.types import Ask
                    return Ask(subject="command",
                               reason=f"允许执行 {name} 吗？")
            return await nxt()

        ctx.on("tools/pre-execute", gate)


default = ApprovalPlugin()
