"""M8 提示词（prompt）验收测试。

对应 specs/05-prompt.md §12 的 8 条验收标准 + 边界情形。
"""

from __future__ import annotations

import pytest

from pyagent.kernel import Context
from pyagent.prompt import (
    CONTEXT_ORDERS,
    SECTION_ORDERS,
    ContextSection,
    MultipleCompleteSectionsError,
    PromptContext,
    PromptSection,
    SystemPromptService,
    ToolProviderResult,
    render,
)
from pyagent.session import (
    Session,
    SessionsService,
    SystemMessageData,
    UserMessageData,
)
from pyagent.llm import SystemMessage, TextBlock, UserMessage


def _svc() -> tuple[Context, SystemPromptService]:
    ctx = Context.root()
    svc = SystemPromptService(ctx)
    ctx.provide("system_prompt", svc)
    return ctx, svc


def _user(text: str) -> UserMessage:
    return UserMessage(content=(TextBlock(text=text),))


# ---------------------------------------------------------------------------
# 1. 排序：注册 order 为 100/0/500 的段，渲染结果按 0/100/500 排列
# ---------------------------------------------------------------------------

def test_sections_sorted_by_order():
    ctx, svc = _svc()
    svc.section(PromptSection(name="b", order=100, text="B"))
    svc.section(PromptSection(name="c", order=500, text="C"))
    svc.section(PromptSection(name="a", order=0, text="A"))

    asm = svc.assemble()
    assert svc.render(asm) == "A\n\nB\n\nC"
    assert [s.order for s in asm.sections] == [0, 100, 500]


def test_same_order_sorted_by_name_for_determinism():
    ctx, svc = _svc()
    svc.section(PromptSection(name="zeta", order=10, text="Z"))
    svc.section(PromptSection(name="alpha", order=10, text="A"))
    asm = svc.assemble()
    assert [s.name for s in asm.sections] == ["alpha", "zeta"]
    assert svc.render(asm) == "A\n\nZ"


# ---------------------------------------------------------------------------
# 2. 遮蔽：全局注册 persona，scoped 再注册同名 → scoped 的生效
# ---------------------------------------------------------------------------

def test_scoped_section_shadows_global():
    ctx, svc = _svc()
    svc.section(PromptSection(name="persona", order=0, text="你是通用助手"))
    key = object()
    svc.section(PromptSection(name="persona", order=0, text="你是代码评审专家"), scope=key)

    assert svc.render(svc.assemble(scope=None)) == "你是通用助手"
    assert svc.render(svc.assemble(scope=key)) == "你是代码评审专家"


# ---------------------------------------------------------------------------
# 3. complete 独占：一个 complete 段 → 其余段被丢弃
# ---------------------------------------------------------------------------

def test_complete_section_exclusive():
    ctx, svc = _svc()
    svc.section(PromptSection(name="normal", order=0, text="NORMAL"))
    svc.section(PromptSection(name="taker", order=100, text="TAKER", complete=True))

    asm = svc.assemble()
    assert svc.render(asm) == "TAKER"


# ---------------------------------------------------------------------------
# 4. complete 冲突：两个 complete 段 → 抛错
# ---------------------------------------------------------------------------

def test_multiple_complete_sections_raises():
    ctx, svc = _svc()
    svc.section(PromptSection(name="t1", order=0, text="T1", complete=True))
    svc.section(PromptSection(name="t2", order=10, text="T2", complete=True))

    with pytest.raises(MultipleCompleteSectionsError):
        svc.assemble()


# ---------------------------------------------------------------------------
# 5. 缓存行为：连续两次 reconcile_system 文本相同 → 日志不新增 system/message
# ---------------------------------------------------------------------------

def test_reconcile_system_same_text_does_not_append():
    ctx, svc = _svc()
    sess = Session("s1")
    svc.section(PromptSection(name="a", order=0, text="A"))

    first = svc.reconcile_system(sess)
    assert first is True
    n_after_first = len(sess.log)

    second = svc.reconcile_system(sess)
    assert second is False
    assert len(sess.log) == n_after_first     # 没有新增任何事件

    third = svc.reconcile_system(sess)
    assert third is False
    assert len(sess.log) == n_after_first


def test_reconcile_system_changed_text_appends_replace():
    ctx, svc = _svc()
    sess = Session("s1")
    svc.section(PromptSection(name="a", order=0, text="A1"))
    svc.reconcile_system(sess)

    # 改段落文本 → 变化
    svc.section(PromptSection(name="a", order=0, text="A2"))  # 同名替换（dict 覆盖）
    changed = svc.reconcile_system(sess)
    assert changed is True

    # 节点 0 被 replace 为 A2
    msgs = sess.derive_messages()
    assert len(msgs) == 1
    assert msgs[0].content[0].text == "A2"


# ---------------------------------------------------------------------------
# 6. 节点 0：首次 reconcile 时，system 消息在 derive_messages() 中位于位置 0
# ---------------------------------------------------------------------------

def test_system_is_node_zero():
    ctx, svc = _svc()
    sess = Session("s1")
    svc.section(PromptSection(name="a", order=0, text="SYS"))
    # spec §9 的顺序：先 reconcile_system（节点 0 占位），再 append user
    svc.reconcile_system(sess)
    sess.append("user/message", _user("hi"))

    msgs = sess.derive_messages()
    assert msgs[0].role == "system"
    assert msgs[0].content[0].text == "SYS"
    assert msgs[-1].role == "user"


# ---------------------------------------------------------------------------
# 7. context 不进缓存前缀：改变 cwd 后，system/message 数量不变，只追加 user 消息
# ---------------------------------------------------------------------------

def test_context_does_not_touch_system_prefix():
    ctx, svc = _svc()
    sess = Session("s1")
    svc.section(PromptSection(name="a", order=0, text="SYS"))

    def working_dir(pc: PromptContext) -> str:
        return f"- Working directory: {pc.cwd}"

    svc.context(ContextSection(name="wd", order=100, text=working_dir))

    svc.reconcile_system(sess, prompt_ctx=PromptContext(cwd="/a"))
    assert sum(1 for e in sess.log if e.type == "system/message") == 1

    # 改 cwd → 只影响 context（追加 user/message），system 不变
    asm = svc.assemble(PromptContext(cwd="/b"))
    ctx_text = svc.refresh_context(asm, PromptContext(cwd="/b"))
    assert "/b" in ctx_text
    # reconcile 同一 text → 不追加 system/message
    assert svc.reconcile_system(sess, prompt_ctx=PromptContext(cwd="/b")) is False
    assert sum(1 for e in sess.log if e.type == "system/message") == 1


def test_refresh_context_only_recomputes_contexts():
    ctx, svc = _svc()
    calls = {"section": 0, "context": 0}

    def section_provider(pc):
        calls["section"] += 1
        return "SYS"

    def context_provider(pc):
        calls["context"] += 1
        return f"- cwd: {pc.cwd}"

    svc.section(PromptSection(name="s", order=0, text=section_provider))
    svc.context(ContextSection(name="c", order=100, text=context_provider))

    asm = svc.assemble(PromptContext(cwd="/x"))
    calls["section"] = 0   # 重置（assemble 已调用一次）
    calls["context"] = 0

    out = svc.refresh_context(asm, PromptContext(cwd="/y"))
    assert calls["context"] == 1
    assert calls["section"] == 0   # sections 不重跑
    assert "/y" in out
    assert "supersedes" in out


# ---------------------------------------------------------------------------
# 8. 变量插值：未定义变量保留原文并 warn
# ---------------------------------------------------------------------------

def test_variable_interpolation_and_undefined_warning(caplog):
    ctx, svc = _svc()
    svc.variable("name", lambda: "World")
    svc.section(PromptSection(name="greet", order=0,
                              text="Hello {{name}} / {{missing}}",
                              interpolate=True))

    with caplog.at_level("WARNING"):
        out = svc.render(svc.assemble())
    assert out == "Hello World / {{missing}}"
    assert any("missing" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 附加：工具提供者 → ToolProviderResult(schemas, known_names)
# ---------------------------------------------------------------------------

def test_tool_provider_result():
    ctx, svc = _svc()

    def provider(pc=None):
        return ToolProviderResult(
            schemas=({"name": "bash", "description": "d", "parameters": {}},),
            known_names=("bash", "read_file"),
        )

    svc.tools(provider)
    asm = svc.assemble()
    assert len(asm.tools.schemas) == 1
    assert asm.tools.known_names == ("bash", "read_file")


def test_tool_provider_error_is_warned_and_continues():
    ctx, svc = _svc()

    def bad(pc=None):
        raise RuntimeError("provider broke")

    def good(pc=None):
        return ToolProviderResult(
            schemas=({"name": "ok", "description": "d", "parameters": {}},),
            known_names=("ok",),
        )

    svc.tools(bad)
    svc.tools(good)
    asm = svc.assemble()
    assert len(asm.tools.schemas) == 1
    assert asm.tools.schemas[0]["name"] == "ok"


# ---------------------------------------------------------------------------
# 附加：SECTION_ORDERS / CONTEXT_ORDERS 常量
# ---------------------------------------------------------------------------

def test_order_constants_present():
    assert SECTION_ORDERS["HARNESS_IDENTITY"] == -1000
    assert SECTION_ORDERS["TOOL_USAGE"] == 1000
    assert CONTEXT_ORDERS["WORKING_DIRECTORY"] == 100
    assert CONTEXT_ORDERS["APPROVAL_POLICY"] == 115


# ---------------------------------------------------------------------------
# 附加：reconcile_system 与 Session 的真实集成（通过 SessionsService）
# ---------------------------------------------------------------------------

def test_reconcile_system_with_session_from_service():
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    svc = SystemPromptService(ctx)
    ctx.provide("system_prompt", svc)

    sess = sessions.create("s1")
    svc.section(PromptSection(name="a", order=0, text="SYS"))

    assert svc.reconcile_system(sess) is True
    events = [e for e in sess.log if e.type == "system/message"]
    assert len(events) == 1
    assert isinstance(events[0].data, SystemMessageData)

    # 第二次相同 → 不追加
    assert svc.reconcile_system(sess) is False
    assert sum(1 for e in sess.log if e.type == "system/message") == 1


# ---------------------------------------------------------------------------
# 附加：SystemPromptService.section 返回 disposer（可撤销）
# ---------------------------------------------------------------------------

def test_section_disposer_removes_section():
    ctx, svc = _svc()
    d = svc.section(PromptSection(name="tmp", order=0, text="TMP"))
    assert "TMP" in svc.render(svc.assemble())
    d()
    assert "TMP" not in svc.render(svc.assemble())


# ---------------------------------------------------------------------------
# 附加：与 TurnLoop 联调 —— 系统提示作为节点 0 进入请求
# ---------------------------------------------------------------------------

async def test_agent_reconciles_system_as_node_zero():
    """TurnLoop 调 system_prompt.reconcile_system → system/message 成为节点 0，
    请求的 messages 第一条是 system。"""
    import asyncio
    from pyagent.agent import (AgentHandle, AgentOptions, AgentRegistry,
                               CreateAgentOptions, TurnLoop)
    from pyagent.llm import (Finish, LlmAdapter, LlmService, TextBlock, TextDelta,
                             UserMessage)
    from pyagent.session import SessionsService
    from pyagent.tools import ToolsService

    seen_roles: list[list[str]] = []

    class MockAdapter(LlmAdapter):
        providers = ("mock",)

        async def stream(self, options):
            seen_roles.append([m.role for m in options.messages])
            yield TextDelta(index=0, text="ok")
            yield Finish(reason="stop")

    ctx = Context.root()
    sessions = SessionsService(ctx); ctx.provide("sessions", sessions)
    llm = LlmService(ctx); ctx.provide("llm", llm)
    llm.register_adapter(("mock",), MockAdapter())
    tools = ToolsService(ctx); ctx.provide("tools", tools)
    sp = SystemPromptService(ctx); ctx.provide("system_prompt", sp)
    sp.section(PromptSection(name="p", order=0, text="SYS-PROMPT"))
    agents = AgentRegistry(ctx); ctx.provide("agents", agents)

    def factory(o, owner):
        s = sessions.create(o.session_id)
        loop = TurnLoop(ctx, o, ctx)
        loop.attach_session(s)

        async def dispose():
            await loop.ctx.fiber.unload()
            agents.remove(o.session_id)

        return AgentHandle(agent=loop, _dispose=dispose)

    agents.set_factory(factory)

    h = agents.create(CreateAgentOptions(
        session_id="s1", options=AgentOptions(provider="mock", model="m")))
    h.agent.followup(UserMessage(content=(TextBlock(text="hi"),)))
    await asyncio.sleep(0.1)

    assert seen_roles and seen_roles[0][0] == "system"
    events = [e.type for e in h.agent.session.log]
    # system/message 在 user/message 之前（节点 0）
    assert events.index("system/message") < events.index("user/message")
    msgs = h.agent.session.derive_messages()
    assert [m.role for m in msgs] == ["system", "user", "assistant"]
    assert msgs[0].content[0].text == "SYS-PROMPT"
