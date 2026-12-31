"""子代理（subagent）测试：契约 / 服务 / spawn activation / 工具 / 控制面 / fork。

覆盖 M0~M5：
- 类型与事件注册、catalog 折叠；
- provider 注册表与 ``ctx.subagents``；
- 进程内 spawn：start_activation（立即返回）→ 后台子级运行 → 结算通知（含最终输出）；
- 深度/容量/审批钉死；子级工具面；
- 模型工具：subagent / send_message / interrupt_agent / list_agents；
- 血缘事件（subagent/catalog 父、subagent/descriptor 子）；
- fork（seed = 父级已完成轮次前缀）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from pyagent.agent import (
    AgentHandle,
    AgentOptions,
    AgentRegistry,
    CreateAgentOptions,
    TurnLoop,
)
from pyagent.approval import ApprovalService
from pyagent.kernel import Context
from pyagent.llm import (
    Finish,
    LlmAdapter,
    LlmService,
    StreamOptions,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    UserMessage,
)
from pyagent.prompt import SystemPromptService
from pyagent.session import SessionsService
from pyagent.subagent.catalog import SubagentCatalogEntry, fold_catalog
from pyagent.subagent.types import (
    ACTIVATION_LIMIT_REACHED,
    DEPTH_EXCEEDED,
    PROVIDER_ADDED_EVENT,
    PROVIDER_REMOVED_EVENT,
    SUBAGENT_CATALOG_EVENT,
    SUBAGENT_DESCRIPTOR_EVENT,
    SUBAGENT_END_EVENT,
    SUBAGENT_START_EVENT,
    SubagentActivationSpec,
    SubagentCatalogData,
    SubagentError,
    SubagentRequest,
    SubagentResult,
)
from pyagent.tools import ToolsService
from pyagent.tools.builtin import register_builtin_tools


# ---------------------------------------------------------------------------
# 夹具：一个带可脚本化 LLM 的最小世界
# ---------------------------------------------------------------------------


class ScriptedAdapter(LlmAdapter):
    """按脚本产出 chunk；每个 step 消费一组脚本。"""

    providers = ("mock",)

    def __init__(self, script: list[list[Any]] | None = None) -> None:
        self.script = list(script or [])
        self.calls = 0

    async def stream(self, options: StreamOptions):
        if self.calls < len(self.script):
            chunks = self.script[self.calls]
        else:
            chunks = [TextDelta(index=0, text="ok"), Finish(reason="stop")]
        self.calls += 1
        for c in chunks:
            yield c


def _world(script: list[list[Any]] | None = None, *, config: dict[str, Any] | None = None):
    """装配：sessions / llm(mock) / tools / prompt / approval / agents / subagent。"""
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    llm = LlmService(ctx)
    ctx.provide("llm", llm)
    adapter = ScriptedAdapter(script)
    llm.register_adapter(("mock",), adapter)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    register_builtin_tools(tools)
    sp = SystemPromptService(ctx)
    ctx.provide("system_prompt", sp)
    approval = ApprovalService(ctx)
    ctx.provide("approval", approval)
    agents = AgentRegistry(ctx)
    ctx.provide("agents", agents)

    handles: dict[str, AgentHandle] = {}

    def factory(o: CreateAgentOptions, owner_ctx: Any) -> AgentHandle:
        s = sessions.create(o.session_id)
        # 与 AgentPlugin 的工厂保持同一行为：fork 的 seed 进入子会话初始历史
        seed = getattr(o, "seed", None)
        if seed:
            from pyagent.agent.plugin import _apply_seed

            _apply_seed(s, seed)
        loop = TurnLoop(ctx, o, ctx)
        loop.attach_session(s)

        async def dispose() -> None:
            loop._disposed = True
            try:
                if loop.phase.kind == "running" and loop.phase.abort is not None:
                    loop.phase.abort.cancel({"kind": "disposed"})
            except Exception:  # noqa: BLE001
                pass
            try:
                await loop.ctx.fiber.unload()
            except Exception:  # noqa: BLE001
                pass
            agents.remove(o.session_id)

        return AgentHandle(agent=loop, _dispose=dispose)

    agents.set_factory(factory)

    from pyagent.subagent.plugin import SubagentPlugin

    SubagentPlugin().apply(ctx, config or {})

    return ctx, sessions, tools, sp, approval, agents, adapter


def _make_agent(agents: AgentRegistry, session_id: str = "A", meta: dict | None = None):
    h = agents.create(CreateAgentOptions(
        session_id=session_id,
        options=AgentOptions(provider="mock", model="m"),
        meta=dict(meta or {}),
    ))
    return h


# ---------------------------------------------------------------------------
# M0：类型 / 事件 / catalog 折叠
# ---------------------------------------------------------------------------


def test_subagent_types_registered():
    from pyagent.kernel.events import event_registry

    for name in (SUBAGENT_CATALOG_EVENT, SUBAGENT_DESCRIPTOR_EVENT,
                 SUBAGENT_START_EVENT, SUBAGENT_END_EVENT,
                 PROVIDER_ADDED_EVENT, PROVIDER_REMOVED_EVENT):
        assert event_registry.is_known(name), name


def test_catalog_fold_is_pure_and_dedupes():
    from pyagent.session.types import SessionEvent

    def ev(seq, child, label="", mode="continuable"):
        return SessionEvent(
            type=SUBAGENT_CATALOG_EVENT, seq=seq, time=0.0,
            data=SubagentCatalogData(child_id=child, label=label, mode=mode, created_at=0.0),
        )

    events = [ev(1, "c1", "first"), ev(2, "c2", "second"), ev(3, "c1", "dup")]
    rows = fold_catalog(events)
    assert [r.id for r in rows] == ["c1", "c2"]
    assert isinstance(rows[0], SubagentCatalogEntry)
    # 纯函数：不修改入参；相同输入相同输出
    assert fold_catalog(events) == rows
    assert len(events) == 3


# ---------------------------------------------------------------------------
# M1：provider 注册表 + 目录
# ---------------------------------------------------------------------------


def test_provider_registry_and_events():
    ctx, sessions, tools, sp, approval, agents, adapter = _world()
    svc = ctx.resolve("subagents")

    seen_added: list[Any] = []
    seen_removed: list[Any] = []
    ctx.on(PROVIDER_ADDED_EVENT, lambda p: seen_added.append(p))
    ctx.on(PROVIDER_REMOVED_EVENT, lambda name: seen_removed.append(name))

    class P:
        name = "custom"
        capabilities = frozenset()
        inherits_parent_context = False

        async def prepare_continuable(self, request):
            return {}

    dispose = svc.register_provider(P())
    assert "custom" in svc.providers()
    assert seen_added and seen_added[-1].name == "custom"
    dispose()
    assert "custom" not in svc.providers()
    assert seen_removed == ["custom"]


def test_register_provider_duplicate_rejected():
    ctx, *_ = _world()
    svc = ctx.resolve("subagents")

    class P:
        name = "dup"
        capabilities = frozenset()
        inherits_parent_context = False

        async def prepare_continuable(self, request):
            return {}

    svc.register_provider(P())
    with pytest.raises(SubagentError) as exc:
        svc.register_provider(P())
    assert exc.value.code == "DUPLICATE_PROVIDER"


def test_list_children_reads_parent_catalog_only():
    ctx, sessions, tools, sp, approval, agents, adapter = _world()
    svc = ctx.resolve("subagents")
    parent = sessions.create("parent")
    parent.append(SUBAGENT_CATALOG_EVENT, SubagentCatalogData(child_id="c1", label="one"))
    parent.append(SUBAGENT_CATALOG_EVENT, SubagentCatalogData(child_id="c2", label="two"))
    rows = svc.list_children("parent")
    assert [r.id for r in rows] == ["c1", "c2"]
    assert [r.label for r in rows] == ["one", "two"]
    # 没有 catalog 的会话 → 空
    empty = sessions.create("empty")
    assert svc.list_children("empty") == []


def test_resolve_max_depth():
    ctx, *_ = _world()
    svc = ctx.resolve("subagents")
    assert svc.resolve_max_depth(None) == 1
    assert svc.resolve_max_depth(2) == 2
    assert svc.resolve_max_depth("provider-managed") is None
    assert svc.resolve_max_depth(0) == 0


# ---------------------------------------------------------------------------
# M2：spawn activation 生命周期 + 摘要回传
# ---------------------------------------------------------------------------


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    """轮询等待条件成立（测试用）。"""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


async def test_spawn_start_returns_immediately_and_notifies_parent():
    # 子级：第一轮说 "child done"（无工具）
    script = [
        [TextDelta(index=0, text="child done"), Finish(reason="stop")],
    ]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    agent = h.agent
    svc = ctx.resolve("subagents")

    act = await svc.start_activation(SubagentActivationSpec(
        parent=agent, provider="spawn",
        request=SubagentRequest(prompt="do the work", label="worker"),
    ))
    # start_activation 立即返回（子级尚未跑完）
    assert act.child_id
    # 子级会话在
    child = agents.get(act.child_id)
    assert child is not None

    # 等子级结算
    await _wait_until(lambda: act.result_future.done())
    result: SubagentResult = act.result_future.result()
    assert result.stop_reason == "completed"
    assert any(b.get("type") == "text" and "child done" in b.get("text", "") for b in result.output)

    # 父级收到结算通知（user/message，source=subagent-settled，含子级最终输出）
    await asyncio.sleep(0.05)
    parent_msgs = [e for e in agent.session.log if e.type == "user/message"]
    settled = [e for e in parent_msgs
               if getattr(getattr(e.data, "message", None), "source", None) == "subagent-settled"]
    assert settled, "parent should receive a subagent-settled notice"
    text = "\n".join(b.text for b in settled[-1].data.message.content if getattr(b, "type", "") == "text")
    assert "child done" in text
    assert act.child_id in text


async def test_spawn_writes_descriptor_and_catalog():
    script = [[TextDelta(index=0, text="done"), Finish(reason="stop")]]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    svc = ctx.resolve("subagents")

    act = await svc.start_activation(SubagentActivationSpec(
        parent=h.agent, provider="spawn",
        request=SubagentRequest(prompt="task", label="lbl"),
    ))
    await _wait_until(lambda: act.result_future.done())
    # 父日志有 subagent/catalog
    parent_cat = [e for e in h.agent.session.log if e.type == SUBAGENT_CATALOG_EVENT]
    assert parent_cat and parent_cat[-1].data.child_id == act.child_id
    assert parent_cat[-1].data.label == "lbl"
    # 子日志有 subagent/descriptor
    child = agents.get(act.child_id)
    # 子级结算后可已被移除；用 sessions 取子会话
    child_session = sessions.get(act.child_id)
    if child_session is not None:
        desc = [e for e in child_session.log if e.type == SUBAGENT_DESCRIPTOR_EVENT]
        assert desc, "child session should carry subagent/descriptor"
        assert desc[0].data.depth >= 1


async def test_delivery_caller_does_not_notify_parent():
    script = [[TextDelta(index=0, text="quiet"), Finish(reason="stop")]]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    svc = ctx.resolve("subagents")

    act = await svc.start_activation(SubagentActivationSpec(
        parent=h.agent, provider="spawn",
        request=SubagentRequest(prompt="task"),
        delivery="caller",
    ))
    await _wait_until(lambda: act.result_future.done())
    await asyncio.sleep(0.05)
    settled = [e for e in h.agent.session.log if e.type == "user/message"
               and getattr(getattr(e.data, "message", None), "source", None) == "subagent-settled"]
    assert settled == []


# ---------------------------------------------------------------------------
# M3：工具 / guidance / 深度 / 容量 / 审批
# ---------------------------------------------------------------------------


def test_subagent_tools_registered_and_guidance():
    ctx, sessions, tools, sp, approval, agents, adapter = _world()
    names = set(tools.visible().keys())
    for t in ("subagent", "send_message", "interrupt_agent", "list_agents"):
        assert t in names, t
    built = sp.assemble()
    texts = {s.name: s for s in built.sections}
    assert "subagent:guidance" in texts
    assert texts["subagent:guidance"].text(None) and "subagent" in texts["subagent:guidance"].text(None)


async def test_subagent_tool_returns_started_and_child_finishes():
    script = [[TextDelta(index=0, text="done by child"), Finish(reason="stop")]]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A", meta={"delegation_depth": 0})
    # 直接调工具
    out = await tools.execute(
        "subagent", {"prompt": "hello child", "label": "w"}, call_id="c1",
        agent=h.agent, session=h.agent.session, turn=1, step=1,
    )
    assert out.is_error is False
    assert out.value["kind"] == "activation"
    child_id = out.value["subagent_id"]
    assert "started subagent" in out.content[0]["text"]

    await _wait_until(lambda: any(
        getattr(getattr(e.data, "message", None), "source", None) == "subagent-settled"
        for e in h.agent.session.log if e.type == "user/message"
    ))


async def test_depth_zero_denies_next_level():
    ctx, sessions, tools, sp, approval, agents, adapter = _world()
    h = _make_agent(agents, "A", meta={"delegation_depth": 1})  # already at depth 1
    out = await tools.execute(
        "subagent", {"prompt": "nested", "max_depth": 1}, call_id="c1",
        agent=h.agent, session=h.agent.session, turn=1, step=1,
    )
    assert out.is_error is True
    assert "depth" in out.content[0]["text"].lower()


def test_active_limit_rejects_second_and_releases():
    async def run():
        ctx, sessions, tools, sp, approval, agents, adapter = _world(
            [[TextDelta(index=0, text="x"), Finish(reason="stop")]],
            config={"max_active_subagents": 1},
        )
        h = _make_agent(agents, "A")
        svc = ctx.resolve("subagents")
        # 第一个 activation 占名额（它的子级跑完后才释放）
        act1 = await svc.start_activation(SubagentActivationSpec(
            parent=h.agent, provider="spawn",
            request=SubagentRequest(prompt="one"),
        ))
        with pytest.raises(SubagentError) as exc:
            await svc.start_activation(SubagentActivationSpec(
                parent=h.agent, provider="spawn",
                request=SubagentRequest(prompt="two"),
            ))
        assert exc.value.code == ACTIVATION_LIMIT_REACHED
        # 等第一个结算，名额释放后再启动成功
        await _wait_until(lambda: act1.result_future.done())
        act3 = await svc.start_activation(SubagentActivationSpec(
            parent=h.agent, provider="spawn",
            request=SubagentRequest(prompt="three"),
        ))
        await _wait_until(lambda: act3.result_future.done())

    asyncio.run(run())


def test_child_approval_policy_is_never():
    async def run():
        ctx, sessions, tools, sp, approval, agents, adapter = _world(
            [[TextDelta(index=0, text="x"), Finish(reason="stop")]],
        )
        h = _make_agent(agents, "A")
        svc = ctx.resolve("subagents")
        act = await svc.start_activation(SubagentActivationSpec(
            parent=h.agent, provider="spawn",
            request=SubagentRequest(prompt="one"),
        ))
        child_session = sessions.get(act.child_id)
        assert approval.get_policy(act.child_id) == "never"

    asyncio.run(run())


def test_child_tools_exclude_delegation_tools():
    async def run():
        ctx, sessions, tools, sp, approval, agents, adapter = _world(
            [[TextDelta(index=0, text="x"), Finish(reason="stop")]],
        )
        h = _make_agent(agents, "A")
        svc = ctx.resolve("subagents")
        act = await svc.start_activation(SubagentActivationSpec(
            parent=h.agent, provider="spawn",
            request=SubagentRequest(prompt="one"),
        ))
        child = agents.get(act.child_id)
        visible = set(tools.visible(child).keys())
        for t in ("subagent", "send_message", "interrupt_agent", "list_agents"):
            assert t not in visible, f"{t} should not be visible to child"
        assert "read_file" in visible

    asyncio.run(run())


# ---------------------------------------------------------------------------
# M4：控制面（send_message / interrupt_agent / list_agents）
# ---------------------------------------------------------------------------


async def test_send_message_adjacent_only():
    script = [
        [TextDelta(index=0, text="child work"), Finish(reason="stop")],
    ]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    svc = ctx.resolve("subagents")
    act = await svc.start_activation(SubagentActivationSpec(
        parent=h.agent, provider="spawn",
        request=SubagentRequest(prompt="work"),
    ))
    child = agents.get(act.child_id)
    assert child is not None
    # 父 → 直接子
    mid = await svc.send_message(h.agent, act.child_id, "from parent")
    assert mid
    # 子 → 直接父
    mid2 = await svc.send_message(child, "A", "from child")
    assert mid2
    # 子 → 无关/祖辈 → 拒绝
    with pytest.raises(SubagentError) as exc:
        await svc.send_message(child, "nobody", "x")
    assert exc.value.code in ("UNAUTHORIZED", "TARGET_NOT_FOUND")
    # 子 → 无关的活体 agent → UNAUTHORIZED
    other = _make_agent(agents, "B")
    with pytest.raises(SubagentError) as exc2:
        await svc.send_message(child, "B", "x")
    assert exc2.value.code == "UNAUTHORIZED"


async def test_interrupt_requires_ancestor():
    script = [[TextDelta(index=0, text="work"), Finish(reason="stop")]]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    svc = ctx.resolve("subagents")
    act = await svc.start_activation(SubagentActivationSpec(
        parent=h.agent, provider="spawn",
        request=SubagentRequest(prompt="work"),
    ))
    child = agents.get(act.child_id)
    assert child is not None
    # 子级自己/无关 → 拒绝
    with pytest.raises(SubagentError) as exc:
        svc.interrupt(act.child_id, requester=child)
    assert exc.value.code == "UNAUTHORIZED"
    # 父（祖先）→ 成功
    svc.interrupt(act.child_id, requester=h.agent)


async def test_list_agents_tool_lists_direct_children():
    script = [[TextDelta(index=0, text="work"), Finish(reason="stop")]]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    svc = ctx.resolve("subagents")
    act = await svc.start_activation(SubagentActivationSpec(
        parent=h.agent, provider="spawn",
        request=SubagentRequest(prompt="work", label="alpha"),
    ))
    out = await tools.execute("list_agents", {}, call_id="c1", agent=h.agent,
                              session=h.agent.session, turn=1, step=1)
    assert out.is_error is False
    assert act.child_id in out.content[0]["text"]
    assert "alpha" in out.content[0]["text"]


# ---------------------------------------------------------------------------
# M5：fork（seed = 父级已完成轮次前缀）
# ---------------------------------------------------------------------------


async def test_fork_provider_seed_is_completed_turn_prefix():
    from pyagent.subagent.fork import ForkProvider

    # 父级：先完成一轮（turn/end）
    ctx, sessions, tools, sp, approval, agents, adapter = _world()
    h = _make_agent(agents, "A")
    parent_session = h.agent.session
    parent_session.append("turn/start", __import__("pyagent.session.types", fromlist=["TurnStartData"]).TurnStartData(turn=1))
    parent_session.append("user/message", __import__("pyagent.session.types", fromlist=["UserMessageData"]).UserMessageData(
        message=UserMessage(content=(__import__("pyagent.llm", fromlist=["TextBlock"]).TextBlock(text="hello"),))))
    parent_session.append("turn/end", __import__("pyagent.session.types", fromlist=["TurnEndData"]).TurnEndData(
        turn=1, reason=__import__("pyagent.session.types", fromlist=["Completed"]).Completed()))
    # 再来一个未完成的 turn
    parent_session.append("turn/start", __import__("pyagent.session.types", fromlist=["TurnStartData"]).TurnStartData(turn=2))
    n_before = len(parent_session.log)

    fork = ForkProvider()
    from pyagent.subagent.types import ContinuableCreateRequest

    prep = await fork.prepare_continuable(ContinuableCreateRequest(cwd="/tmp", session_id="c1", parent=h.agent))
    assert prep.get("seed")
    seed = prep["seed"]
    # seed 止于最后一个 turn/end（不包含 turn 2）
    types = [e.type for e in seed]
    assert types[-1] == "turn/end"
    assert "turn/start" in types
    assert len(seed) < n_before
    # 无已完成轮次 → 空（等价 spawn）
    sessions2 = sessions  # noqa: F841
    ctx2, sessions_b, tools_b, sp_b, approval_b, agents_b, adapter_b = _world()
    hb = _make_agent(agents_b, "B")
    prep2 = await fork.prepare_continuable(ContinuableCreateRequest(cwd="/tmp", session_id="c2", parent=hb.agent))
    assert prep2 == {}


async def test_fork_tool_registered_when_provider_present():
    ctx, sessions, tools, sp, approval, agents, adapter = _world()
    from pyagent.subagent.fork import ForkProvider
    svc = ctx.resolve("subagents")
    # fork provider 已由插件注册 → 工具也已注册
    assert svc.get_provider("fork") is not None
    assert "subagent_fork" in tools.visible()
    # 描述措辞：fork 继承上下文 —— 「看不到进行中的轮次」
    desc = tools.visible()["subagent_fork"].description
    assert "in-flight" in desc.lower() or "进行中" in desc


# ---------------------------------------------------------------------------
# M5：fork 激活（seed 真正进入子会话）
# ---------------------------------------------------------------------------


async def test_fork_activation_seeds_child_history():
    from pyagent.session.types import (
        Completed as _Completed,
        TurnEndData as _TurnEndData,
        TurnStartData as _TurnStartData,
        UserMessageData as _UserMessageData,
    )
    from pyagent.llm import TextBlock

    script = [
        [TextDelta(index=0, text="forked child done"), Finish(reason="stop")],
    ]
    ctx, sessions, tools, sp, approval, agents, adapter = _world(script)
    h = _make_agent(agents, "A")
    parent_session = h.agent.session
    # 父级已有 1 个完成轮 + 1 个进行中轮
    parent_session.append("turn/start", _TurnStartData(turn=1))
    parent_session.append("user/message", _UserMessageData(
        message=UserMessage(content=(TextBlock(text="parent turn text"),))))
    parent_session.append("turn/end", _TurnEndData(turn=1, reason=_Completed()))
    parent_session.append("turn/start", _TurnStartData(turn=2))
    parent_session.append("user/message", _UserMessageData(
        message=UserMessage(content=(TextBlock(text="in-flight text"),))))

    svc = ctx.resolve("subagents")
    act = await svc.start_activation(SubagentActivationSpec(
        parent=h.agent, provider="fork",
        request=SubagentRequest(prompt="fork task"),
    ))
    await _wait_until(lambda: act.result_future.done())
    child_session = sessions.get(act.child_id)
    text = "\n".join(
        str(getattr(b, "text", "")) for m in child_session.derive_messages()
        for b in (getattr(m, "content", None) or ())
    ) if child_session is not None else ""
    assert "parent turn text" in text, "child should see parent's completed turn"
    assert "in-flight text" not in text, "child must not see the in-flight turn"
    assert "fork task" in text, "child should get its own task"
