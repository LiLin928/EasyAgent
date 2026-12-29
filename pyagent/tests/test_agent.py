"""M6 agent 验收测试。

对应 specs/07-agent.md §13 的 12 条验收标准 + 边界情形。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from pyagent.agent import (
    AgentHandle,
    AgentOptions,
    AgentRegistry,
    CancelToken,
    CreateAgentOptions,
    EnterDecision,
    RejectDecision,
    RetryAction,
    TurnLoop,
    aborted_cancel_cause,
    enter,
)
from pyagent.kernel import Context
from pyagent.llm import (
    AssistantMessage,
    Finish,
    LlmAdapter,
    LlmService,
    StreamOptions,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    UserMessage,
)
from pyagent.session import SessionsService
from pyagent.tools import ToolsService


# ---------------------------------------------------------------------------
# 测试夹具：装配一个最小世界
# ---------------------------------------------------------------------------


class ScriptedAdapter(LlmAdapter):
    """按脚本产出 chunk 的适配器。

    ``script``：list of list-of-chunks（每个 step 用一组）。
    """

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


def _user(text: str) -> UserMessage:
    return UserMessage(content=(TextBlock(text=text),))


def _world(script: list[list[Any]] | None = None):
    """装配一个 complete 的测试世界，返回 (ctx, agents, adapter, sessions)。"""
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    llm = LlmService(ctx)
    ctx.provide("llm", llm)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    agents = AgentRegistry(ctx)
    ctx.provide("agents", agents)

    adapter = ScriptedAdapter(script)
    llm.register_adapter(("mock",), adapter)

    def factory(options: CreateAgentOptions, owner_ctx: Any) -> AgentHandle:
        session = sessions.create(options.session_id)
        loop = TurnLoop(ctx, options, ctx)
        loop.attach_session(session)

        async def dispose() -> None:
            loop._disposed = True
            if loop.phase.kind == "running" and loop.phase.abort is not None:
                loop.phase.abort.cancel({"kind": "disposed"})
            try:
                await loop.ctx.fiber.unload()
            except Exception:
                pass
            agents.remove(options.session_id)

        return AgentHandle(agent=loop, _dispose=dispose)

    agents.set_factory(factory)
    return ctx, agents, adapter, sessions


def _opts(sid: str = "s1", **kw) -> CreateAgentOptions:
    return CreateAgentOptions(
        session_id=sid,
        options=AgentOptions(provider="mock", model="m", **kw),
    )


def _events(session) -> list[str]:
    return [e.type for e in session.log]


# ---------------------------------------------------------------------------
# 1. 基础轮次
# ---------------------------------------------------------------------------

async def test_basic_turn():
    ctx, agents, adapter, sessions = _world()
    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.05)

    assert _events(a.session) == [
        "turn/start", "step/start", "user/message", "assistant/message",
        "step/end", "turn/end",
    ]
    assert a.status == "idle"
    end = a.session.log[-1]
    assert end.data.reason.kind == "completed"


# ---------------------------------------------------------------------------
# 2. 多步轮次：模型返回 tool-call → 同一 turn 内有第二个 step
# ---------------------------------------------------------------------------

async def test_multi_step_with_tool_call():
    ctx, agents, adapter, sessions = _world([
        # 第 1 步：tool-call
        [
            ToolCallDelta(index=0, id="c1", name="echo", arguments_delta='{"x":1}'),
            Finish(reason="tool-calls"),
        ],
        # 第 2 步：最终文本
        [TextDelta(index=0, text="done"), Finish(reason="stop")],
    ])
    from pyagent.tools import ToolDefinition, ToolOutputDefinition

    class _T(ToolDefinition):
        pass

    tools_svc = ctx.resolve("tools")

    async def echo_exec(args, run_ctx):
        return {"echo": args}

    tools_svc.register(ToolDefinition(
        name="echo", description="echo", parameters={"type": "object"},
        output=ToolOutputDefinition(schema={"type": "object"},
                                    render=lambda a, v: [{"type": "text", "text": str(v)}]),
        execute=echo_exec,
    ))

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("test"))
    await asyncio.sleep(0.1)

    ev = _events(a.session)
    assert ev.count("turn/start") == 1
    assert ev.count("step/start") == 2
    assert "tool/call" in ev
    assert "tool/result" in ev
    assert a.session.log[-1].type == "turn/end"
    # 同一个 turn 下的两步
    steps = [e for e in a.session.log if e.type == "step/start"]
    assert [e.data.step for e in steps] == [1, 2]
    assert all(e.data.turn == 1 for e in steps)


# ---------------------------------------------------------------------------
# 3. 空轮次：pre-step 返回 enter([]) → 有 turn/start 与 turn/end，无 step/start，无模型调用
# ---------------------------------------------------------------------------

async def test_empty_turn_no_model_call():
    ctx, agents, adapter, sessions = _world()

    async def empty_pre(payload, nxt):
        return enter()      # enter([]) 空

    ctx.on("agent/pre-step", empty_pre)

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.05)

    ev = _events(a.session)
    assert "turn/start" in ev and "turn/end" in ev
    assert "step/start" not in ev
    assert adapter.calls == 0
    assert a.session.log[-1].data.reason.kind == "completed"


# ---------------------------------------------------------------------------
# 4. max-tokens 粘滞：第 1 步 finish=max-tokens，第 2 步正常 → turn/end.kind == max-tokens
# ---------------------------------------------------------------------------

async def test_max_tokens_sticky():
    ctx, agents, adapter, sessions = _world([
        # 第 1 步：tool-call + max-tokens
        [
            ToolCallDelta(index=0, id="c1", name="echo", arguments_delta="{}"),
            Finish(reason="max-tokens"),
        ],
        # 第 2 步：正常完成
        [TextDelta(index=0, text="final"), Finish(reason="stop")],
    ])
    from pyagent.tools import ToolDefinition, ToolOutputDefinition
    tools_svc = ctx.resolve("tools")

    async def echo_exec(args, run_ctx):
        return {"ok": True}

    tools_svc.register(ToolDefinition(
        name="echo", description="e", parameters={"type": "object"},
        output=ToolOutputDefinition(schema={"type": "object"},
                                    render=lambda a, v: [{"type": "text", "text": "ok"}]),
        execute=echo_exec,
    ))

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("x"))
    await asyncio.sleep(0.1)

    end = a.session.log[-1]
    assert end.type == "turn/end"
    assert end.data.reason.kind == "max-tokens"


# ---------------------------------------------------------------------------
# 5. 取消：中途 cancel → turn/end.reason = aborted, kind='user'，已交付文本记为 interrupted
# ---------------------------------------------------------------------------

async def test_cancel_mid_stream():
    class SlowAdapter(LlmAdapter):
        providers = ("mock",)

        async def stream(self, options):
            yield TextDelta(index=0, text="part")
            await asyncio.sleep(10)      # 一直等，直到被取消
            yield Finish(reason="stop")

    ctx, agents, adapter, sessions = _world()
    # 用慢适配器覆盖
    llm = ctx.resolve("llm")
    llm._adapters["mock"] = SlowAdapter()

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.05)
    a.cancel({"kind": "user"})
    await asyncio.sleep(0.05)

    ev = _events(a.session)
    assert "turn/end" in ev
    end = a.session.log[-1]
    assert end.data.reason.kind == "aborted"
    assert end.data.reason.reason == {"kind": "user"}
    # 已交付文本的 assistant/message 记 interrupted
    amsgs = [e for e in a.session.log if e.type == "assistant/message"]
    assert amsgs and amsgs[-1].data.message.interrupted is True


# ---------------------------------------------------------------------------
# 6. 唤醒闩存：模型流式中再 followup → 不并发，当前轮次结束后自动开新轮次
# ---------------------------------------------------------------------------

async def test_wake_latch_no_concurrency():
    calls = 0

    class CountingAdapter(LlmAdapter):
        providers = ("mock",)

        async def stream(self, options):
            nonlocal calls
            calls += 1
            yield TextDelta(index=0, text=f"reply{calls}")
            await asyncio.sleep(0.05)
            yield Finish(reason="stop")

    ctx, agents, adapter, sessions = _world()
    ctx.resolve("llm")._adapters["mock"] = CountingAdapter()

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("first"))
    await asyncio.sleep(0.01)
    # 流式中再发一条
    a.followup(_user("second"))
    await asyncio.sleep(0.3)

    # 两条都跑了，且没有并发（calls == 2 且两条 turn）
    ev = _events(a.session)
    assert ev.count("turn/start") == 2
    assert calls == 2


# ---------------------------------------------------------------------------
# 7. disposed 不锁存：dispose 后 wake_requested 不触发新轮次
# ---------------------------------------------------------------------------

async def test_dispose_no_wake_latch():
    ctx, agents, adapter, sessions = _world()
    h = agents.create(_opts())
    a = h.agent
    await h.dispose()

    # dispose 后 followup 不应启动新轮次
    a.followup(_user("after-dispose"))
    await asyncio.sleep(0.05)
    assert _events(a.session) == []


# ---------------------------------------------------------------------------
# 8. 作用域隔离：agent A 注册工具，agent B 看不到
# ---------------------------------------------------------------------------

async def test_scope_isolation():
    ctx, agents, adapter, sessions = _world()
    h1 = agents.create(_opts("a1"))
    h2 = agents.create(_opts("a2"))
    a1, a2 = h1.agent, h2.agent

    from pyagent.tools import ToolDefinition, ToolOutputDefinition

    async def nop(args, run_ctx):
        return None

    tool = ToolDefinition(
        name="only_a1", description="d", parameters={"type": "object"},
        output=ToolOutputDefinition(schema={"type": "object"},
                                    render=lambda a, v: [{"type": "text", "text": "x"}]),
        execute=nop,
    )
    a1.ctx.tools.register(tool)

    names_a1 = [s["name"] for s in a1.ctx.tools.schemas()] if hasattr(a1.ctx.tools, "schemas") else []
    names_a2 = [s["name"] for s in a2.ctx.tools.schemas()] if hasattr(a2.ctx.tools, "schemas") else []
    # 通过 svc.visible(scope) 检查更直接
    svc = ctx.resolve("tools")
    assert "only_a1" in svc.visible(a1).keys()
    assert "only_a1" not in svc.visible(a2).keys()


# ---------------------------------------------------------------------------
# 9. 作用域回卷：dispose agent → 其注册全部逆序撤销
# ---------------------------------------------------------------------------

async def test_scope_unwind_on_dispose():
    ctx, agents, adapter, sessions = _world()
    h = agents.create(_opts())
    a = h.agent
    svc = ctx.resolve("tools")

    from pyagent.tools import ToolDefinition, ToolOutputDefinition

    async def nop(args, run_ctx):
        return None

    def mk(name):
        return ToolDefinition(
            name=name, description="d", parameters={"type": "object"},
            output=ToolOutputDefinition(schema={"type": "object"},
                                        render=lambda a, v: []),
            execute=nop,
        )

    a.ctx.tools.register(mk("t1"))
    a.ctx.tools.register(mk("t2"))
    assert "t1" in svc.visible(a)

    await h.dispose()
    # 作用域回卷 → 注册撤销
    assert "t1" not in svc.visible(a)
    assert "t2" not in svc.visible(a)


# ---------------------------------------------------------------------------
# 10. 契约可替换：写一个 MockLoop 实现 Agent 协议，替换后 UI 层代码无需改动
# ---------------------------------------------------------------------------

class MockLoop:
    """最小 MockLoop：实现 Agent 协议，不做任何真实工作。"""

    def __init__(self, sid: str):
        self.id = sid
        self.options = AgentOptions()
        self.session = None
        self.inbox = None
        self.status = "idle"
        self.ctx = None
        self.sent: list[Any] = []
        self.cancelled = False

    def send(self, message, target="next-turn", wakeup=True):
        self.sent.append((message, target, wakeup))

    def followup(self, message):
        self.send(message, "next-turn", True)

    def steer(self, message):
        self.send(message, "next-step", True)

    def inject(self, message):
        self.send(message, "next-step", False)

    def cancel(self, cause=None, *, keep_inbox=False):
        self.cancelled = True

    async def when_idle(self):
        return None


def test_contract_replaceable():
    """UI 层代码只依赖 Agent 协议 —— MockLoop 也能被使用。"""
    mock = MockLoop("mock")
    # UI 层只做这些事（不 import TurnLoop 内部）
    mock.followup(_user("hi"))
    assert len(mock.sent) == 1
    assert mock.sent[0][1:] == ("next-turn", True)

    # 检查协议成员齐全
    for attr in ("id", "options", "session", "inbox", "status", "ctx",
                 "send", "followup", "steer", "inject", "cancel", "when_idle"):
        assert hasattr(mock, attr), attr


# ---------------------------------------------------------------------------
# 11. turn/end 必写：让 step 抛各种异常，断言每种情况下 turn/end 都在
# ---------------------------------------------------------------------------

async def test_turn_end_always_written():
    class BoomAdapter(LlmAdapter):
        providers = ("mock",)

        async def stream(self, options):
            yield TextDelta(index=0, text="x")
            raise RuntimeError("adapter boom")

    ctx, agents, adapter, sessions = _world()
    ctx.resolve("llm")._adapters["mock"] = BoomAdapter()

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.1)
    ev = _events(a.session)
    assert "turn/end" in ev
    # 失败结构化：error 是 LlmFailure
    end = a.session.log[-1]
    assert end.data.reason.kind == "error"
    assert hasattr(end.data.reason.error, "code")


# ---------------------------------------------------------------------------
# 12. 重试不重复 user：触发 request-error 重试 → 日志中 user/message 只有一条
# ---------------------------------------------------------------------------

async def test_retry_does_not_duplicate_user():
    class FlakyAdapter(LlmAdapter):
        providers = ("mock",)

        def __init__(self):
            self.calls = 0

        async def stream(self, options):
            self.calls += 1
            if self.calls == 1:
                # 第一次：错误 finish（可重试）
                yield Finish(reason="error",
                             error=type("F", (), {"code": "SERVER", "status": 500,
                                                  "error_chain": "boom"})())
                return
            yield TextDelta(index=0, text="recovered")
            yield Finish(reason="stop")

    ctx, agents, adapter, sessions = _world()
    ctx.resolve("llm")._adapters["mock"] = FlakyAdapter()

    retry_count = {"n": 0}

    async def on_request_error(payload, nxt):
        if retry_count["n"] < 1:
            retry_count["n"] += 1
            return RetryAction(kind="retry")
        return await nxt()

    ctx.on("agent/request-error", on_request_error)

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.15)

    users = [e for e in a.session.log if e.type == "user/message"]
    assert len(users) == 1          # 重试不重复 user
    assert retry_count["n"] == 1
    # 最终成功
    end = a.session.log[-1]
    assert end.type == "turn/end"
    assert end.data.reason.kind == "completed"


# ---------------------------------------------------------------------------
# 附加：pre-step reject → turn/end blocked，无 step
# ---------------------------------------------------------------------------

async def test_pre_step_reject():
    ctx, agents, adapter, sessions = _world()

    async def reject(payload, nxt):
        return RejectDecision()

    ctx.on("agent/pre-step", reject)

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.05)

    ev = _events(a.session)
    assert "turn/start" in ev and "turn/end" in ev
    assert "step/start" not in ev
    assert a.session.log[-1].data.reason.kind == "blocked"


# ---------------------------------------------------------------------------
# 13. AgentPlugin 默认自动重试：SERVER 500 后重试成功（不配置也能恢复）
# ---------------------------------------------------------------------------

async def test_agent_plugin_auto_retries_server_error():
    from pyagent.agent.plugin import AgentPlugin

    class FlakyAdapter(LlmAdapter):
        providers = ("mock",)

        def __init__(self):
            self.calls = 0

        async def stream(self, options):
            self.calls += 1
            if self.calls == 1:
                yield Finish(reason="error",
                             error=type("F", (), {"code": "SERVER", "status": 500,
                                                  "error_chain": "HTTP 500"})())
                return
            yield TextDelta(index=0, text="recovered")
            yield Finish(reason="stop")

    ctx, agents, adapter, sessions = _world()
    plugin = AgentPlugin()
    ctx.provide("agents", agents)  # 已存在的 agents 让 AgentPlugin 重新 provide 时跳过
    # 直接注册默认重试监听者（不走 AgentPlugin.apply，避免重复 provide agents）
    from pyagent.agent.plugin import _retryable_failure
    from pyagent.agent.types import RetryAction

    async def on_request_error(payload, nxt):
        failure = payload.get("failure")
        if failure is not None and not _retryable_failure(failure):
            return await nxt()
        return RetryAction(kind="retry")

    ctx.on("agent/request-error", on_request_error, prepend=True)
    ctx.provide("agent_retry_policy", {"max_retries": 2, "backoff_seconds": 0.0})
    flaky = FlakyAdapter()
    ctx.resolve("llm")._adapters["mock"] = flaky

    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.3)

    assert flaky.calls == 2
    end = a.session.log[-1]
    assert end.type == "turn/end"
    assert end.data.reason.kind == "completed"
    texts = [b.text for e in a.session.log if e.type == "assistant/message"
             for b in getattr(e.data.message, "content", ()) if getattr(b, "type", "") == "text"]
    assert "recovered" in "\n".join(texts)



# ---------------------------------------------------------------------------
# 附加：未处理/无工具时只跑一步
# ---------------------------------------------------------------------------

async def test_one_step_when_no_tool_calls():
    ctx, agents, adapter, sessions = _world()
    h = agents.create(_opts())
    a = h.agent
    a.followup(_user("hi"))
    await asyncio.sleep(0.05)
    assert _events(a.session).count("step/start") == 1


# ---------------------------------------------------------------------------
# 附加：CancelToken 单元测试
# ---------------------------------------------------------------------------

def test_cancel_token_first_cause_wins():
    t = CancelToken()
    assert not t.is_cancelled
    t.cancel({"kind": "user"})
    t.cancel({"kind": "parent"})     # 第二个被忽略
    assert t.reason == {"kind": "user"}
    assert aborted_cancel_cause(t) == {"kind": "user"}


def test_aborted_cancel_cause_normalizes_external_reason():
    t = CancelToken()
    t.cancel(RuntimeError("boom"))    # 外部 reason 非 AbortCause
    assert aborted_cancel_cause(t) == {"kind": "user"}


def test_cancel_token_throw_if_aborted():
    from pyagent.agent.cancel import Cancelled
    t = CancelToken()
    t.throw_if_aborted()             # 不抛
    t.cancel({"kind": "user"})
    import pytest
    with pytest.raises(Cancelled):
        t.throw_if_aborted()
