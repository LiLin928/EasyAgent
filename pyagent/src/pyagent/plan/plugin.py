"""PlanPlugin —— 把计划模式接入 kernel（base bundle 的 ``plan`` 条目）。

注册内容：
- ``ctx.plan_mode``（``PlanModeService``）；
- 系统提示段落 ``plan_policy``（order = ``SECTION_ORDERS['PLAN_POLICY']``）；
- 工具 ``exit_plan_mode``（始终注册，工具目录稳定）；
- ``tools/pre-execute`` 闸门（计划模式拒绝写/执行类工具）；
- ``agent/pre-step`` 监听者（把 pending 的计划模式选择落成 ``plan/mode``）。
"""

from __future__ import annotations

from typing import Any

from pyagent.prompt.types import SECTION_ORDERS, PromptSection
from pyagent.tools.types import ToolDefinition, ToolOutputDefinition

from .service import PlanModeService
from .types import EXIT_TOOL_NAME, SECTION_NAME


def _plan_text_of(result: Any) -> str:
    """把 ``exit_plan_mode`` 的结果渲染成模型可见文本。"""
    if isinstance(result, dict) and result.get("approved") is True:
        return (
            "Plan approved — plan mode exited; carry out the plan starting with "
            "your next step."
        )
    reason = result.get("reason") if isinstance(result, dict) else None
    if reason == "rejected":
        return (
            "The user rejected the plan; stay in plan mode, revise the plan, and "
            "call exit_plan_mode again."
        )
    return (
        "The plan review was cancelled or unavailable; keep planning and call "
        "exit_plan_mode again when ready (or the user can send /plan off)."
    )


class PlanPlugin:
    name = "plan"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册计划模式服务、提示段落、退出工具与闸门。"""
        import pyagent.plan.types  # noqa: F401  (注册 plan/mode 等事件名)
        import pyagent.agent.types  # noqa: F401  (确保 agent/pre-step 事件名已注册)
        import pyagent.tools.pipeline  # noqa: F401  (确保 tools/pre-execute 事件名已注册)

        cfg = config if isinstance(config, dict) else {}
        svc = PlanModeService(ctx, cfg)
        ctx.provide("plan_mode", svc)

        # 系统提示段落：动态 callable，计划模式激活时非空
        prompt = ctx.try_resolve("system_prompt")
        if prompt is not None:
            prompt.section(PromptSection(
                name=SECTION_NAME,
                order=SECTION_ORDERS.get("PLAN_POLICY", 500),
                text=svc.policy_text,
            ))

        # 退出工具
        tools = ctx.try_resolve("tools")
        if tools is not None:
            tools.register(ToolDefinition(
                name=EXIT_TOOL_NAME,
                description=(
                    "Use only in plan mode. Present your plan for the user's review "
                    "and, on approval, leave plan mode. The user may approve (carry "
                    "out the plan from your next step) or keep planning with feedback."
                ),
                parameters={
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "plan": {
                            "type": "string",
                            "description": (
                                "The complete plan, as markdown, starting with a "
                                "'# ' heading that names it; include '## Changes', "
                                "'## Verification' and '## Risks' sections."
                            ),
                        },
                    },
                    "required": ["plan"],
                },
                output=ToolOutputDefinition(
                    schema={
                        "type": "object",
                        "properties": {
                            "approved": {"type": "boolean"},
                            "reason": {"type": "string"},
                        },
                    },
                    render=lambda args, value: [
                        {"type": "text", "text": _plan_text_of(value)}
                    ],
                ),
                execute=svc.submit_plan,
                is_concurrency_safe=lambda args: False,
            ))

        # 工具闸门（写/执行类工具在计划模式中被拒）
        ctx.on("tools/pre-execute", svc.guard_tool)
        # pending 计划模式选择在下一个被接受的步骤前落成事件
        ctx.on("agent/pre-step", svc.on_pre_step)
        # 回合结束兜底：计划模式激活但本 turn 没调 exit_plan_mode → 提醒模型补交评审
        ctx.on("agent/turn-stopping", svc.on_turn_stopping)


default = PlanPlugin()
