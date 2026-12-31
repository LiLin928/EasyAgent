"""多智能体（方案 1：A/B）测试。

验证：
- build_agents 建 A/B 后工具可见性按 allow 过滤（A 无 bash，B 有）
- A 直接调 bash → not available
- A/B 的系统提示按 scoped 段落渲染（互不相同、各自节点 0）
- dispose 后从注册表移除
- agent.meta.cwd 被写进 meta
"""

from __future__ import annotations

import asyncio

import pytest

from pyagent.agent_profiles import (
    PROFILES,
    AgentProfile,
    build_agents,
    dispose_agents,
    profile_by_id,
)
from pyagent.kernel import Context
from pyagent.prompt import PromptSection, SystemPromptService
from pyagent.session import SessionsService
from pyagent.tools import ToolsService, register_builtin_tools


def _world(tmp_path):
    """搭一个最小的 ctx：sessions / tools / prompt / agents（简化工厂，不用 TurnLoop）。"""
    from pyagent.agent import AgentRegistry

    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    register_builtin_tools(tools)
    from pyagent.skill.tool import create_skill_tool, skill_tool
    tools.register(skill_tool)
    tools.register(create_skill_tool)
    # 计划模式插件（提供 exit_plan_mode 工具）；每个 agent 的 allow 白名单必须包含它
    from pyagent.plan.plugin import PlanPlugin
    PlanPlugin().apply(ctx, {})
    # 子代理插件：注册 subagent / 控制工具（A 的白名单含它们；B 不含）
    from pyagent.subagent.plugin import SubagentPlugin
    SubagentPlugin().apply(ctx, {})
    sp = SystemPromptService(ctx)
    ctx.provide("system_prompt", sp)
    sp.section(PromptSection(name="harness_identity", order=-1000, text="You are a helpful AI assistant."))
    agents = AgentRegistry(ctx)
    ctx.provide("agents", agents)

    class _FakeAgent:
        def __init__(self, o):
            from pyagent.kernel.context import Context as C
            self.id = o.session_id
            self.meta = dict(o.meta or {})
            self.options = o.options
            self.ctx = ctx.scoped(self)
            self.session = sessions.create(o.session_id)

        async def when_idle(self):
            pass

    class _FakeHandle:
        def __init__(self, agent, o):
            self.agent = agent
            self._o = o

        async def dispose(self):
            agents.remove(self.agent.id)

    def factory(o, owner_ctx):
        a = _FakeAgent(o)
        return _FakeHandle(a, o)

    agents.set_factory(factory)
    return ctx, sessions, tools, sp, agents


async def test_build_agents_creates_ab_with_restricted_tools(tmp_path):
    ctx, sessions, tools, sp, agents = _world(tmp_path)
    handles = build_agents(ctx, workspace=tmp_path / "ws")
    assert set(handles) >= {"A", "B"}

    a = handles["A"].agent
    b = handles["B"].agent
    # 工具可见性：A 不含 bash，B 含 bash
    names_a = {t["name"] for t in tools.schemas(a)}
    names_b = {t["name"] for t in tools.schemas(b)}
    assert "bash" not in names_a
    assert "bash" in names_b
    for t in ("read_file", "write_file", "glob", "grep", "skill", "create_skill"):
        assert t in names_a and t in names_b
    # 计划模式的退出工具必须对每个 agent 可见（否则模型无法提交方案评审）
    assert "exit_plan_mode" in names_a
    assert "exit_plan_mode" in names_b
    # A 已确认：委派 + 控制工具对 A 可见，对 B 不可见
    for t in ("subagent", "send_message", "interrupt_agent", "list_agents"):
        assert t in names_a, f"{t} should be visible to A"
        assert t not in names_b, f"{t} must NOT be visible to B"

    # A 直接 execute bash → not available
    out = await tools.execute("bash", {"command": "echo x"}, scope=a)
    assert out.is_error is True
    assert "not available" in out.content[0]["text"]

    await dispose_agents(handles)
    assert agents.get("A") is None
    assert agents.get("B") is None


async def test_agent_meta_cwd_and_role_prompt(tmp_path):
    ctx, sessions, tools, sp, agents = _world(tmp_path)
    handles = build_agents(ctx, workspace=tmp_path / "ws")
    a = handles["A"].agent
    assert a.meta["cwd"].endswith("A")
    assert a.meta["role"] == "A"
    # 角色段已注册到 scoped 层（scope=A）
    asm_a = sp.assemble(scope=a)
    asm_b = sp.assemble(scope=handles["B"].agent)
    text_a = sp.render(asm_a)
    text_b = sp.render(asm_b)
    assert "文档/文件智能体" in text_a
    assert "编码智能体" in text_b
    assert text_a != text_b
    await dispose_agents(handles)


async def test_reconcile_system_produces_per_agent_node0(tmp_path):
    ctx, sessions, tools, sp, agents = _world(tmp_path)
    handles = build_agents(ctx, workspace=tmp_path / "ws")
    a = handles["A"].agent
    b = handles["B"].agent
    # 用 prompt_ctx 触发 reconcile（直接调 service，模拟 loop._reconcile_system）
    from pyagent.prompt import PromptContext
    sp.reconcile_system(a.session, scope=a, prompt_ctx=PromptContext(agent=a, session=a.session))
    sp.reconcile_system(b.session, scope=b, prompt_ctx=PromptContext(agent=b, session=b.session))
    msgs_a = a.session.derive_messages()
    msgs_b = b.session.derive_messages()
    assert msgs_a[0].role == "system" and msgs_b[0].role == "system"
    assert msgs_a[0].content[0].text != msgs_b[0].content[0].text
    await dispose_agents(handles)


def test_profile_lookup():
    assert profile_by_id("A") is not None
    assert profile_by_id("B") is not None
    assert profile_by_id("nope") is None
    assert len(PROFILES) >= 2
