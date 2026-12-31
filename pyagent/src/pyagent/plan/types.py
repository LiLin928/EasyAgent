"""计划模式（plan mode）的数据结构、事件注册与接口常量。

对应 dsh: packages/plan/plan-mode 的持久事件 ``plan/mode``。

本包是可选插件（base bundle 里的 ``plan`` 条目），负责：
- ``/plan``、``/plan off``、``/plan <message>`` 命令；
- 系统提示段落 ``plan_policy``（仅在计划模式激活时非空）；
- 退出工具 ``exit_plan_mode``（提交方案并触发用户评审）；
- ``tools/pre-execute`` 闸门（计划模式期间直接拒绝写/执行类工具）。

所有状态都是**仅记日志、整值替换**的事件 ``plan/mode``（不进入模型历史），
因此会话刷新/重连后可以从日志折叠恢复。
"""

from __future__ import annotations

from dataclasses import dataclass

from pyagent.kernel.events import event_registry

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 计划模式状态事件（仅记日志，非 surface）。
PLAN_MODE_EVENT = "plan/mode"
#: 计划模式命令提示事件（仅记日志，非 surface，供 UI 显示命令反馈）。
PLAN_NOTICE_EVENT = "plan/notice"
#: 退出计划模式的工具名（始终注册，工具目录稳定）。
EXIT_TOOL_NAME = "exit_plan_mode"
#: 系统提示里的计划引导段落名。
SECTION_NAME = "plan_policy"
#: 评审请求的 ``review_kind`` 值（前端据此渲染方案评审面板）。
REVIEW_KIND = "plan"

#: 默认的只读工具白名单（计划模式期间放行）。
DEFAULT_READONLY_TOOLS: frozenset[str] = frozenset({
    "read_file", "glob", "grep", "skill", "read", "subagent", "list_agents",
})

#: 确认类文本（用户在聊天框输入而不是点评审面板时，服务端把它当作评审回答）。
#: 仅当存在挂起的方案评审时才生效（见 ``PlanModeService.confirm_plan_review``）。
CONFIRM_WORDS: frozenset[str] = frozenset({
    "确认", "确认执行", "确认批准", "批准", "同意", "可以", "执行", "好的", "好",
    "yes", "y", "ok", "okay", "approve", "approved", "confirm",
})

#: 拒绝/继续修改类文本。
REJECT_WORDS: frozenset[str] = frozenset({
    "拒绝", "不同意", "不批准", "取消", "继续修改", "修改", "再改改",
    "no", "n", "reject", "rejected", "cancel",
})

#: 计划模式激活时注入的系统提示（可由配置 ``section`` 覆盖）。
DEFAULT_SECTION = """You are in plan mode. Stay in plan mode until the user approves your plan through exit_plan_mode or switches the session mode with /plan off.

Rules:
- Explore and read only: do not modify files or run commands while planning.
- When the plan is ready, you MUST submit it by calling the exit_plan_mode tool. Do NOT just write the plan in your reply text — a plan that was only written as text has NOT been submitted and cannot be approved.
- The exit_plan_mode argument is the complete plan as Markdown that starts with a "# " heading. The plan must include at least these sections: "## Changes" (what you will change and where), "## Verification" (how you will check the result), and "## Risks" (known trade-offs).
- Call exit_plan_mode with the complete plan and wait for its result before doing anything else. The user approves in the review panel; after approval plan mode exits and you carry out the plan from your next step.
- Imperative language to implement changes means plan the implementation, not execute it. A user's conversational agreement — including words like 确认 / 批准 / 同意 / yes / ok — approves nothing by itself; only an approved exit_plan_mode review does. Fold the confirmed decision into the plan and submit it through exit_plan_mode.
"""


# ---------------------------------------------------------------------------
# 事件数据
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanModeData:
    """``plan/mode`` 事件载荷：计划模式是否激活（整值替换）。"""

    active: bool


@dataclass(frozen=True)
class PlanNoticeData:
    """``plan/notice`` 事件载荷：命令/状态提示（仅给 UI 看，不进模型历史）。"""

    kind: str = "info"          # info | error
    text: str = ""


# ---------------------------------------------------------------------------
# 注册事件名（供 ctx.on / session.append 用）
# ---------------------------------------------------------------------------

event_registry.register(PLAN_MODE_EVENT, PlanModeData)
event_registry.register(PLAN_NOTICE_EVENT, PlanNoticeData)

__all__ = [
    "PLAN_MODE_EVENT",
    "PLAN_NOTICE_EVENT",
    "EXIT_TOOL_NAME",
    "SECTION_NAME",
    "REVIEW_KIND",
    "DEFAULT_READONLY_TOOLS",
    "DEFAULT_SECTION",
    "CONFIRM_WORDS",
    "REJECT_WORDS",
    "PlanModeData",
    "PlanNoticeData",
]
