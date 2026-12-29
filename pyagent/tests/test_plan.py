"""计划模式（``/plan`` 先出方案 → 用户批准 → 再执行）测试。

覆盖：
- ``PlanPlugin`` 注册 ``exit_plan_mode`` 工具、``plan_policy`` 段落、闸门与 pre-step；
- ``/plan``、``/plan off``、``/plan <message>`` 的命令解析（空闲立即生效 / 运行中 pending）；
- ``exit_plan_mode`` 校验（必须在计划模式，必须以 ``# `` 开头）、批准/拒绝/不可用路径；
- ``tools/pre-execute`` 闸门：计划模式拒绝写/执行类工具，只读放行；
- 方案评审请求经 ``ctx.approval.request`` 携带 ``review_kind='plan'`` 与方案原文；
- 运行中 ``/plan`` 由 ``agent/pre-step`` 落成 ``plan/mode`` 事件；
- 投影恢复：从会话日志的 ``plan/mode`` 折叠状态。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pyagent.approval import ApprovalService
from pyagent.kernel import Context
from pyagent.llm import (
    Finish,
    LlmAdapter,
    LlmService,
    StreamOptions,
    TextBlock,
    TextDelta,
    UserMessage,
)
from pyagent.plan import (
    EXIT_TOOL_NAME,
    PLAN_MODE_EVENT,
    PlanModeService,
    PlanNoticeData,
)
from pyagent.plan.plugin import PlanPlugin
from pyagent.prompt import PromptContext, PromptSection, SystemPromptService
from pyagent.session import SessionsService
from pyagent.tools import ToolsService
from pyagent.tools.types import ToolDefinition, ToolOutputDefinition


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


class _FakeAgent:
    """最小 Agent 替身：只需要 session / status / inbox / followup / steer。"""

    def __init__(self, session: Any, status: str = "idle") -> None:
        self.id = session.id
        self.session = session
        self.status = status
        self.inbox = object()
        self.followups: list[Any] = []
        self.steers: list[Any] = []

    def followup(self, message: Any) -> None:
        self.followups.append(message)

    def steer(self, message: Any) -> None:
        self.steers.append(message)


def _echo_tool(name: str, ran: list[str] | None = None) -> ToolDefinition:
    async def body(args: Any, run_ctx: Any) -> Any:
        if ran is not None:
            ran.append(name)
        return {"ok": True}

    return ToolDefinition(
        name=name,
        description=f"test tool {name}",
        parameters={"type": "object"},
        output=ToolOutputDefinition(
            schema={"type": "object"},
            render=lambda a, v: [{"type": "text", "text": str(v)}],
        ),
        execute=body,
    )


def _world(*, enforce: str = "deny"):
    """装配最小世界：sessions + tools + prompt + approval + plan。"""
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    prompt = SystemPromptService(ctx)
    ctx.provide("system_prompt", prompt)
    approval = ApprovalService(ctx)
    ctx.provide("approval", approval)
    PlanPlugin().apply(ctx, {"enforce": enforce})
    ran: list[str] = []
    for name in ("read_file", "glob", "grep", "skill", "write_file", "bash"):
        tools.register(_echo_tool(name, ran))
    session = sessions.create("s1")
    agent = _FakeAgent(session)
    return ctx, tools, prompt, approval, agent, session, ran


def _events(session: Any, type_: str) -> list[Any]:
    return [e for e in session.log if e.type == type_]


def _last_plan_active(session: Any) -> bool | None:
    for e in reversed(session.log):
        if e.type == PLAN_MODE_EVENT:
            return bool(e.data.active)
    return None


# ---------------------------------------------------------------------------
# 1. /plan 命令
# ---------------------------------------------------------------------------


def test_plan_command_enters_and_queues_message():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")

    consumed = svc.consume_command(agent, "/plan 给项目加一个 hello.txt")
    assert consumed is True
    # 计划模式立即生效（空闲）
    assert _last_plan_active(session) is True
    assert svc.is_active(session) is True
    # 任务文本作为用户消息提交
    assert len(agent.followups) == 1
    text = agent.followups[0].content[0].text
    assert text == "给项目加一个 hello.txt"
    # 提示事件（给 UI）
    notices = _events(session, "plan/notice")
    assert notices and "进入计划模式" in notices[-1].data.text


def test_plan_without_message_only_switches_mode():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    assert svc.consume_command(agent, "/plan") is True
    assert svc.is_active(session) is True
    assert agent.followups == []


def test_plan_off_leaves_mode_and_does_not_submit_message():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    assert svc.consume_command(agent, "/plan off") is True
    assert svc.is_active(session) is False
    assert _last_plan_active(session) is False
    assert agent.followups == []


def test_non_plan_text_is_not_consumed():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    assert svc.consume_command(agent, "hello /plan") is False
    assert svc.consume_command(agent, "/planfoo") is False
    assert _events(session, PLAN_MODE_EVENT) == []


def test_plan_during_running_turn_is_pending_until_pre_step():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    agent.status = "running"
    assert svc.consume_command(agent, "/plan do it") is True
    # 运行中：没有立刻 append plan/mode
    assert _events(session, PLAN_MODE_EVENT) == []
    assert svc.state(session) == {"active": False, "pending": True}

    async def run():
        async def nxt():
            return "enter"

        return await svc.on_pre_step({"agent": agent}, nxt)

    assert asyncio.run(run()) == "enter"
    assert _last_plan_active(session) is True
    assert svc.state(session) == {"active": True, "pending": False}


# ---------------------------------------------------------------------------
# 2. 系统提示段落
# ---------------------------------------------------------------------------


def test_plan_policy_section_only_when_active():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    built = prompt.assemble(PromptContext(agent=agent))
    texts = {s.name: s for s in built.sections}
    assert "plan_policy" in texts
    # 计划模式未激活：段落文本为空
    sec: PromptSection = texts["plan_policy"]
    assert sec.text(PromptContext(agent=agent)) == ""

    svc.consume_command(agent, "/plan")
    assert "plan mode" in sec.text(PromptContext(agent=agent)).lower()
    # 退出后再次为空
    svc.consume_command(agent, "/plan off")
    assert sec.text(PromptContext(agent=agent)) == ""


# ---------------------------------------------------------------------------
# 3. exit_plan_mode 工具
# ---------------------------------------------------------------------------


def _run_tool(tools: ToolsService, name: str, args: Any, agent: Any, session: Any):
    return asyncio.run(tools.execute(
        name, args, call_id="c1", agent=agent, session=session, turn=1, step=1,
    ))


def test_exit_plan_mode_requires_plan_mode():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    out = _run_tool(tools, EXIT_TOOL_NAME, {"plan": "# P\n## Changes\nx"}, agent, session)
    assert out.is_error is True
    assert "only available in plan mode" in out.content[0]["text"]


def test_exit_plan_mode_requires_heading():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    out = _run_tool(tools, EXIT_TOOL_NAME, {"plan": "no heading"}, agent, session)
    assert out.is_error is True
    assert "heading" in out.content[0]["text"]


def test_exit_plan_mode_approval_roundtrip():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    seen: list[Any] = []

    async def responder(req: Any, nxt: Any) -> str:
        seen.append(req)
        return "allowed-once"

    ctx.on("approval/request", responder)
    out = _run_tool(tools, EXIT_TOOL_NAME, {"plan": "# Plan\n## Changes\n- a\n## Verification\n- b"}, agent, session)
    assert out.is_error is False
    assert out.value == {"approved": True}
    assert "approved" in out.content[0]["text"].lower()
    assert seen and seen[0].review_kind == "plan"
    assert seen[0].plan.startswith("# Plan")
    # 批准后退出计划模式
    assert svc.is_active(session) is False
    assert _last_plan_active(session) is False


def test_exit_plan_mode_rejected_keeps_plan_mode():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")

    async def responder(req: Any, nxt: Any) -> str:
        return "rejected"

    ctx.on("approval/request", responder)
    out = _run_tool(tools, EXIT_TOOL_NAME, {"plan": "# Plan\n## Changes\nx"}, agent, session)
    assert out.is_error is False
    assert out.value == {"approved": False, "reason": "rejected"}
    assert "rejected" in out.content[0]["text"].lower()
    assert svc.is_active(session) is True


def test_exit_plan_mode_unavailable_keeps_plan_mode():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")

    async def responder(req: Any, nxt: Any) -> str:
        return "unavailable"

    ctx.on("approval/request", responder)
    out = _run_tool(tools, EXIT_TOOL_NAME, {"plan": "# Plan\n## Changes\nx"}, agent, session)
    assert out.value == {"approved": False, "reason": "unavailable"}
    assert svc.is_active(session) is True


def test_exit_plan_mode_without_approval_service_raises():
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    prompt = SystemPromptService(ctx)
    ctx.provide("system_prompt", prompt)
    PlanPlugin().apply(ctx, {})
    session = sessions.create("s1")
    agent = _FakeAgent(session)
    ctx.resolve("plan_mode").consume_command(agent, "/plan")
    out = _run_tool(tools, EXIT_TOOL_NAME, {"plan": "# P\n## Changes\nx"}, agent, session)
    assert out.is_error is True
    assert "approval channel" in out.content[0]["text"]


# ---------------------------------------------------------------------------
# 4. 工具闸门
# ---------------------------------------------------------------------------


def test_guard_denies_write_tools_in_plan_mode():
    for name in ("write_file", "bash"):
        ctx, tools, prompt, approval, agent, session, ran = _world()
        svc = ctx.resolve("plan_mode")
        svc.consume_command(agent, "/plan")
        out = _run_tool(tools, name, {}, agent, session)
        assert out.is_error is True, name
        assert name not in ran, name
        assert "plan mode" in out.content[0]["text"]


def test_guard_allows_readonly_tools_in_plan_mode():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    out = _run_tool(tools, "read_file", {}, agent, session)
    assert out.is_error is False
    assert "read_file" in ran


def test_guard_does_not_block_after_exit():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    svc.consume_command(agent, "/plan off")
    out = _run_tool(tools, "write_file", {}, agent, session)
    assert out.is_error is False
    assert "write_file" in ran


def test_guard_enforce_ask_returns_ask():
    ctx, tools, prompt, approval, agent, session, ran = _world(enforce="ask")
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")

    async def responder(req: Any, nxt: Any) -> str:
        return "allowed-once"

    ctx.on("approval/request", responder)
    out = _run_tool(tools, "write_file", {}, agent, session)
    # ask 模式下走审批；responder 放行 → 工具执行
    assert out.is_error is False
    assert "write_file" in ran


# ---------------------------------------------------------------------------
# 5. 状态折叠恢复
# ---------------------------------------------------------------------------


def test_state_folds_from_session_log():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    session.append(PLAN_MODE_EVENT, __import__("pyagent.plan.types", fromlist=["PlanModeData"]).PlanModeData(active=True))
    # 新服务实例（模拟重启）：仍能从日志折叠出 active
    fresh = PlanModeService(ctx, {})
    assert fresh.is_active(session) is True

    session.append(PLAN_MODE_EVENT, __import__("pyagent.plan.types", fromlist=["PlanModeData"]).PlanModeData(active=False))
    assert fresh.is_active(session) is False
    assert svc.is_active(session) is False


# ---------------------------------------------------------------------------
# 6. 计划通知事件
# ---------------------------------------------------------------------------


def test_notice_event_carries_text():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    ctx.resolve("plan_mode").consume_command(agent, "/plan")
    notices = _events(session, "plan/notice")
    assert notices
    data = notices[-1].data
    assert isinstance(data, PlanNoticeData)
    assert data.kind == "info"


# ---------------------------------------------------------------------------
# 7. 回合结束兜底（agent/turn-stopping）
# ---------------------------------------------------------------------------


class _FakeRuntime:
    """假 WebRuntime：记录 answer_approval 调用。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def answer_approval(self, approval_id: str, outcome: str) -> bool:
        self.calls.append((approval_id, outcome))
        return True


def test_turn_stopping_nudges_once_per_turn():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan 做一件事")
    agent.status = "running"

    svc.on_turn_stopping({"agent": agent, "turn": 1})
    assert len(agent.steers) == 1
    text = agent.steers[0].content[0].text
    assert "exit_plan_mode" in text
    # 同一 turn 第二次不再提醒
    svc.on_turn_stopping({"agent": agent, "turn": 1})
    assert len(agent.steers) == 1
    # 换 turn 再提醒一次
    svc.on_turn_stopping({"agent": agent, "turn": 2})
    assert len(agent.steers) == 2


def test_turn_stopping_no_nudge_when_exit_plan_mode_called():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    # 模拟本 turn 调用过 exit_plan_mode
    from pyagent.session.types import ToolCallData

    session.append("tool/call", ToolCallData(turn=1, step=1, call_id="c1",
                                             name=EXIT_TOOL_NAME, arguments="{}"))
    svc.on_turn_stopping({"agent": agent, "turn": 1})
    assert agent.steers == []


def test_turn_stopping_no_nudge_when_not_in_plan_mode():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.on_turn_stopping({"agent": agent, "turn": 1})
    assert agent.steers == []


def test_turn_stopping_no_nudge_while_review_pending():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    svc._pending_review_id[session.id] = "req-1"   # 模拟评审已发出、等回答
    svc.on_turn_stopping({"agent": agent, "turn": 1})
    assert agent.steers == []


# ---------------------------------------------------------------------------
# 8. 文本「确认」路由到挂起的方案评审
# ---------------------------------------------------------------------------


def test_confirm_plan_review_routes_to_answer_approval():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    runtime = _FakeRuntime()
    ctx.provide("web_runtime", runtime)
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    svc._pending_review_id[session.id] = "req-9"

    assert svc.confirm_plan_review(agent, "确认") == "allowed-once"
    assert runtime.calls == [("req-9", "allowed-once")]
    assert svc.confirm_plan_review(agent, "同意") == "allowed-once"
    assert svc.confirm_plan_review(agent, "拒绝") == "rejected"
    assert runtime.calls[-1] == ("req-9", "rejected")
    # 非确认/拒绝词不处理
    assert svc.confirm_plan_review(agent, "帮我看看别的") is None


def test_confirm_plan_review_without_pending_review_returns_none():
    ctx, tools, prompt, approval, agent, session, ran = _world()
    runtime = _FakeRuntime()
    ctx.provide("web_runtime", runtime)
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    assert svc.pending_review(session) is None
    assert svc.confirm_plan_review(agent, "确认") is None
    assert runtime.calls == []
