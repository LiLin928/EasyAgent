"""M9 Web 服务（server）验收测试。

对应 specs/11-web.md §11 的 8 条验收标准（后端部分）+ 边界情形。

前端折叠器纯性由 web/src/reducer.test.ts（vitest）验证；
这里验证后端：路由 / SSE / 审批往返 / 回环限制 / 事件流。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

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
    TextBlock,
    TextDelta,
    UserMessage,
)
from pyagent.server import (
    MAX_BODY_BYTES,
    WebRuntime,
    WebServerConfig,
    WebServerService,
    create_app,
    format_sse,
)
from pyagent.server.app import _sse_stream
from pyagent.session import SessionsService
from pyagent.tools import ToolsService


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

class ScriptedAdapter(LlmAdapter):
    providers = ("mock",)

    def __init__(self, script=None):
        self.script = list(script or [])

    async def stream(self, options):
        chunks = self.script.pop(0) if self.script else [TextDelta(index=0, text="ok"), Finish(reason="stop")]
        for c in chunks:
            yield c


def _world(script=None):
    ctx = Context.root()
    sessions = SessionsService(ctx); ctx.provide("sessions", sessions)
    llm = LlmService(ctx); ctx.provide("llm", llm)
    adapter = ScriptedAdapter(script)
    llm.register_adapter(("mock",), adapter)
    tools = ToolsService(ctx); ctx.provide("tools", tools)
    agents = AgentRegistry(ctx); ctx.provide("agents", agents)
    approval = ApprovalService(ctx); ctx.provide("approval", approval)

    def factory(o: CreateAgentOptions, owner_ctx):
        s = sessions.create(o.session_id)
        loop = TurnLoop(ctx, o, ctx)
        loop.attach_session(s)

        async def dispose():
            await loop.ctx.fiber.unload()
            agents.remove(o.session_id)

        return AgentHandle(agent=loop, _dispose=dispose)

    agents.set_factory(factory)
    h = agents.create(CreateAgentOptions(session_id="s1",
                                         options=AgentOptions(provider="mock", model="m")))
    return ctx, h.agent, adapter


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _user(text: str) -> UserMessage:
    return UserMessage(content=(TextBlock(text=text),))


# ---------------------------------------------------------------------------
# 1. 对话闭环：POST /api/prompt → 事件进入 session（SSE 转发由 bus 覆盖）
# ---------------------------------------------------------------------------

async def test_prompt_returns_202_and_enqueues():
    ctx, agent, adapter = _world()
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)

    async with _client(app) as c:
        r = await c.post("/api/prompt", json={"text": "hi"})
        assert r.status_code == 202
        assert r.json()["status"] == "queued"

    await asyncio.sleep(0.1)
    events = [e.type for e in agent.session.log]
    assert "user/message" in events
    assert "assistant/message" in events


# ---------------------------------------------------------------------------
# 4. 审批：SSE 推 approval → POST /api/approval/{id} → 工具继续
# ---------------------------------------------------------------------------

async def test_approval_roundtrip_via_http():
    ctx = Context.root()
    rt = WebRuntime(ctx)
    app = create_app(ctx, rt)

    # 直接在 event loop 里调用 runtime.ask_browser 模拟一次审批请求
    from pyagent.approval.types import ApprovalRequest

    req = ApprovalRequest(subject="command", reason="danger")

    # 订阅 SSE 总线，拿到 approval 推送
    q = rt.bus.subscribe()

    async def answerer():
        # 等 approval 推送
        name, payload = await asyncio.wait_for(q.get(), timeout=2)
        assert name == "approval"
        assert payload["id"] == str(req.id)
        # 浏览器 POST 回答
        async with _client(app) as c:
            r = await c.post(f"/api/approval/{req.id}", json={"outcome": "allowed-once"})
            assert r.status_code == 200
            assert r.json()["ok"] is True

    task = asyncio.create_task(answerer())
    outcome = await rt.ask_browser(req)
    await task
    rt.bus.unsubscribe(q)
    assert outcome == "allowed-once"


async def test_approval_timeout_is_unavailable(monkeypatch):
    ctx = Context.root()
    rt = WebRuntime(ctx)
    from pyagent.approval.types import ApprovalRequest

    # 缩短超时以便测试
    import pyagent.server.runtime as runtime_mod
    monkeypatch.setattr(runtime_mod, "APPROVAL_TIMEOUT_SECONDS", 0.05)

    req = ApprovalRequest(subject="command", reason="danger")
    outcome = await rt.ask_browser(req)
    assert outcome == "unavailable"      # 超时绝不能是 allowed-once


async def test_approval_answer_unknown_id_returns_false():
    ctx = Context.root()
    rt = WebRuntime(ctx)
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.post("/api/approval/does-not-exist", json={"outcome": "allowed-once"})
        assert r.status_code == 200
        assert r.json()["ok"] is False


# ---------------------------------------------------------------------------
# 5. 重连补全：SSE 带 since 只补 seq > since
# ---------------------------------------------------------------------------

async def test_sse_baseline_respects_since():
    ctx, agent, adapter = _world()
    rt = WebRuntime(ctx, agent_id="s1")

    # 先产生一些事件
    agent.session.append("turn/start", __import__("pyagent.session", fromlist=["TurnStartData"]).TurnStartData(turn=1))
    agent.session.append("user/message", _user("hi"))
    # 建一个假 request 直接把 _sse_stream 当异步生成器跑（不走 ASGI 流式）

    class FakeRequest:
        async def is_disconnected(self):
            return True      # 只要基线，不进入等待循环

    agen = _sse_stream(FakeRequest(), rt, since=1)
    frames = []
    try:
        async for frame in agen:
            frames.append(frame)
            if len(frames) >= 2:
                break
    finally:
        await agen.aclose()

    # since=1 → 只发 seq>1 的事件（seq 从 2 开始）
    assert frames and "event: session" in frames[0]
    payload = json.loads(frames[0].split("data: ", 1)[1].strip())
    assert payload["seq"] == 2


def test_sse_format():
    frame = format_sse("session", {"type": "user/message", "seq": 1})
    assert frame.startswith("event: session\n")
    assert frame.endswith("\n\n")
    assert json.loads(frame.split("data: ", 1)[1])["seq"] == 1


# ---------------------------------------------------------------------------
# 6. 刷新恢复：GET /api/session → 返回全量事件
# ---------------------------------------------------------------------------

async def test_get_session_returns_all_events():
    ctx, agent, adapter = _world()
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)

    async with _client(app) as c:
        await c.post("/api/prompt", json={"text": "hi"})
        await asyncio.sleep(0.1)
        r = await c.get("/api/session")
        assert r.status_code == 200
        events = r.json()["events"]
        types = [e["type"] for e in events]
        assert "user/message" in types
        assert "assistant/message" in types


# ---------------------------------------------------------------------------
# 7. 回环限制：host=0.0.0.0 → 拒绝启动
# ---------------------------------------------------------------------------

def test_loopback_only_refuses_0000():
    ctx = Context.root()
    with pytest.raises(ValueError, match="loopback"):
        WebServerService(ctx, WebServerConfig(host="0.0.0.0"))


def test_loopback_allows_127_and_localhost():
    ctx = Context.root()
    WebServerService(ctx, WebServerConfig(host="127.0.0.1"))
    WebServerService(ctx, WebServerConfig(host="localhost"))


# ---------------------------------------------------------------------------
# 附加：POST /api/cancel
# ---------------------------------------------------------------------------

async def test_cancel_endpoint():
    ctx, agent, adapter = _world()
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.post("/api/cancel")
        assert r.status_code == 200
        assert r.json()["ok"] is True


# ---------------------------------------------------------------------------
# 附加：404 JSON + 请求体超大 413（由 MAX_BODY_BYTES 约束）
# ---------------------------------------------------------------------------

async def test_unknown_route_returns_json_404():
    ctx = Context.root()
    rt = WebRuntime(ctx)
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.get("/does-not-exist")
        assert r.status_code == 404
        assert r.json()["error"] == "not found"


def test_max_body_bytes_constant():
    assert MAX_BODY_BYTES == 1_000_000


# ---------------------------------------------------------------------------
# 附加：无 agent 时 /api/prompt 返回 409
# ---------------------------------------------------------------------------

async def test_prompt_without_agent_409():
    ctx = Context.root()
    rt = WebRuntime(ctx)       # 没设 agent_id，也没有 agents 服务
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.post("/api/prompt", json={"text": "hi"})
        assert r.status_code == 409


# ---------------------------------------------------------------------------
# 附加：并发的 SSE 订阅者都能收到 session 事件（EventBus fanout）
# ---------------------------------------------------------------------------

async def test_event_bus_fanout():
    from pyagent.server.sse import EventBus

    bus = EventBus()
    q1 = bus.subscribe()
    q2 = bus.subscribe()
    bus.publish("session", {"seq": 1})
    assert await asyncio.wait_for(q1.get(), 1) == ("session", {"seq": 1})
    assert await asyncio.wait_for(q2.get(), 1) == ("session", {"seq": 1})
    bus.unsubscribe(q1)
    assert bus.subscriber_count == 1


# ---------------------------------------------------------------------------
# 附加：静态资源（web/dist）—— 回归：/assets 必须映射到 dist/assets
# ---------------------------------------------------------------------------

async def test_static_assets_served(tmp_path):
    """Vite 产物：dist/index.html + dist/assets/*，URL /assets/x.js 必须 200。"""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        '<html><script type="module" src="/assets/app.js"></script></html>',
        encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('hi')", encoding="utf-8")

    ctx = Context.root()
    app = create_app(ctx, WebRuntime(ctx), web_dist=dist)
    async with _client(app) as c:
        r_index = await c.get("/")
        assert r_index.status_code == 200
        assert "/assets/app.js" in r_index.text

        r_js = await c.get("/assets/app.js")
        assert r_js.status_code == 200
        assert "console.log" in r_js.text


async def test_static_assets_404_for_missing_file(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    ctx = Context.root()
    app = create_app(ctx, WebRuntime(ctx), web_dist=dist)
    async with _client(app) as c:
        r = await c.get("/assets/nope.js")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# 附加：Ctrl+C 退出路径（回归：stop 不应把 KeyboardInterrupt 抛出来）
# ---------------------------------------------------------------------------

async def test_stop_swallows_keyboard_interrupt():
    """uvicorn 退出时会重放 SIGINT（asyncio 抛 KeyboardInterrupt），stop 不应把它抛出来。"""
    from pyagent.server import WebServerConfig, WebServerService

    ws = WebServerService(Context.root(), WebServerConfig(host="127.0.0.1", port=0))

    class _Boom:
        """await 时抛 KeyboardInterrupt（模拟 uvicorn capture_signals 的 raise_signal）。"""
        def __await__(self):
            raise KeyboardInterrupt()
            yield  # pragma: no cover

    ws._task = _Boom()
    await ws.stop()          # 修复前：KeyboardInterrupt 冒出来 → 测试失败
    assert ws._task is None


# ---------------------------------------------------------------------------
# 附加：轨迹（/api/trace）与流式 chunk 转发（assistant-chunk）
# ---------------------------------------------------------------------------

async def test_trace_endpoint_returns_messages_and_stats():
    ctx, agent, adapter = _world()
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)

    async with _client(app) as c:
        await c.post("/api/prompt", json={"text": "hi"})
        await asyncio.sleep(0.1)
        r = await c.get("/api/trace")
        assert r.status_code == 200
        body = r.json()
        assert "messages" in body and "stats" in body
        assert body["stats"]["events"] > 0
        roles = [m["role"] for m in body["messages"]]
        assert "user" in roles
        assert "assistant" in roles


async def test_trace_endpoint_without_session():
    ctx = Context.root()
    rt = WebRuntime(ctx)
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.get("/api/trace")
        assert r.status_code == 200
        assert r.json() == {"messages": [], "stats": {"events": 0}}


async def test_assistant_stream_publishes_assistant_chunk():
    """agent/assistant-stream 的 TextDelta → SSE 的 assistant-chunk。"""
    from pyagent.llm import TextDelta

    ctx = Context.root()
    rt = WebRuntime(ctx)
    q = rt.bus.subscribe()
    try:
        ctx.emit("agent/assistant-stream", None, TextDelta(index=0, text="hello"))
        name, payload = await asyncio.wait_for(q.get(), timeout=2)
        assert name == "assistant-chunk"
        assert payload["type"] == "text"
        assert payload["text"] == "hello"
        assert "agent_id" in payload
    finally:
        rt.bus.unsubscribe(q)


async def test_assistant_stream_ignores_non_text_chunks():
    """Finish / UsageChunk 不产生 assistant-chunk（只推文本增量）。"""
    from pyagent.llm import Finish

    ctx = Context.root()
    rt = WebRuntime(ctx)
    q = rt.bus.subscribe()
    try:
        ctx.emit("agent/assistant-stream", None, Finish(reason="stop"))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(q.get(), timeout=0.2)
    finally:
        rt.bus.unsubscribe(q)


# ---------------------------------------------------------------------------
# 附加（多智能体）：/api/agents + agent 参数 + SSE 载荷带 id
# ---------------------------------------------------------------------------

def _two_agents():
    """建 A/B 两个 agent 的 world（复用 _world 的构造逻辑，手动登记 B）。"""
    ctx, agent_a, adapter = _world()
    # 用同一个 factory 再建 B（session_id="B"）
    agents = ctx.resolve("agents")
    hb = agents.create(CreateAgentOptions(
        session_id="B", options=AgentOptions(provider="mock", model="m")))
    return ctx, agent_a, hb.agent, adapter


async def test_api_agents_lists_ids():
    ctx, a, b, _ = _two_agents()
    rt = WebRuntime(ctx, agent_id="A")
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.get("/api/agents")
        assert r.status_code == 200
        ids = [x["id"] for x in r.json()["agents"]]
        assert set(ids) >= {"A", "B"} or set(ids) >= {"s1", "B"}


async def test_prompt_with_agent_param_targets_that_agent():
    ctx, a, b, _ = _two_agents()
    rt = WebRuntime(ctx, agent_id="A")
    rt.set_session_id("A")
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.post("/api/prompt", json={"text": "hi B", "agent": "B"})
        assert r.status_code == 202
    await asyncio.sleep(0.1)
    # B 的会话有 user 消息；A 的没有
    assert any(e.type == "user/message" for e in b.session.log)
    assert not any(e.type == "user/message" for e in a.session.log)


async def test_session_endpoint_with_agent_query():
    ctx, a, b, _ = _two_agents()
    rt = WebRuntime(ctx, agent_id="A")
    rt.set_session_id("A")
    app = create_app(ctx, rt)
    async with _client(app) as c:
        await c.post("/api/prompt", json={"text": "for B", "agent": "B"})
        await asyncio.sleep(0.1)
        r_b = await c.get("/api/session?agent=B")
        r_a = await c.get("/api/session?agent=A")
        assert any(e["type"] == "user/message" for e in r_b.json()["events"])
        assert not any(e["type"] == "user/message" for e in r_a.json()["events"])


async def test_sse_session_payload_has_session_id():
    ctx, a, b, _ = _two_agents()
    rt = WebRuntime(ctx, agent_id="A")
    rt.set_session_id("A")
    q = rt.bus.subscribe()
    try:
        a.session.append("turn/start", __import__(
            "pyagent.session", fromlist=["TurnStartData"]).TurnStartData(turn=1))
        name, payload = await asyncio.wait_for(q.get(), timeout=2)
        assert name == "session"
        assert payload["session_id"] == a.session.id
        assert payload["type"] == "turn/start"
    finally:
        rt.bus.unsubscribe(q)


async def test_approval_payload_carries_agent_id():
    from pyagent.approval.types import ApprovalRequest

    ctx = Context.root()
    rt = WebRuntime(ctx)
    q = rt.bus.subscribe()
    req = ApprovalRequest(subject="command", reason="x", agent_id="B")
    seen = {}

    async def answerer():
        name, payload = await asyncio.wait_for(q.get(), timeout=2)
        seen["name"] = name
        seen["payload"] = payload
        # 从 payload 拿到 id，答复（allowed-once）让 ask_browser 立刻返回
        rt.answer_approval(payload["id"], "allowed-once")

    task = asyncio.create_task(answerer())
    out = await rt.ask_browser(req)
    await task
    rt.bus.unsubscribe(q)
    assert seen["name"] == "approval"
    assert seen["payload"]["agent_id"] == "B"
    assert out == "allowed-once"


async def test_trace_endpoint_with_agent_query():
    ctx, a, b, _ = _two_agents()
    rt = WebRuntime(ctx, agent_id="A")
    rt.set_session_id("A")
    app = create_app(ctx, rt)
    async with _client(app) as c:
        await c.post("/api/prompt", json={"text": "hi", "agent": "B"})
        await asyncio.sleep(0.1)
        r = await c.get("/api/trace?agent=B")
        assert r.status_code == 200
        roles = [m["role"] for m in r.json()["messages"]]
        assert "user" in roles


# ---------------------------------------------------------------------------
# 计划模式：/plan 命令入口 + 方案评审 SSE 载荷
# ---------------------------------------------------------------------------


async def test_plan_command_is_consumed_by_server():
    ctx, agent, adapter = _world()
    from pyagent.plan.plugin import PlanPlugin

    PlanPlugin().apply(ctx, {})
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)

    async with _client(app) as c:
        r = await c.post("/api/prompt", json={"text": "/plan 给项目加一个 hello.txt"})
        assert r.status_code == 202
        assert r.json()["status"] == "plan-command"

    await asyncio.sleep(0.1)
    types = [e.type for e in agent.session.log]
    assert "plan/mode" in types
    # 命令文本本身不作为 user/message 进入历史；但 /plan <message> 的任务文本会进入
    users = [e for e in agent.session.log if e.type == "user/message"]
    assert any("给项目加一个 hello.txt" in str(e.data) for e in users)


async def test_plan_off_command_is_consumed_by_server():
    ctx, agent, adapter = _world()
    from pyagent.plan.plugin import PlanPlugin

    PlanPlugin().apply(ctx, {})
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)

    async with _client(app) as c:
        await c.post("/api/prompt", json={"text": "/plan"})
        await asyncio.sleep(0.05)
        r = await c.post("/api/prompt", json={"text": "/plan off"})
        assert r.status_code == 202
        assert r.json()["status"] == "plan-command"

    await asyncio.sleep(0.1)
    modes = [e.data.active for e in agent.session.log if e.type == "plan/mode"]
    assert modes and modes[-1] is False


async def test_plan_review_approval_payload_carries_plan_and_kind():
    """方案评审的 approval SSE 载荷带 review_kind='plan' 与方案原文。"""
    from pyagent.approval.types import ApprovalRequest

    ctx = Context.root()
    rt = WebRuntime(ctx)
    q = rt.bus.subscribe()
    req = ApprovalRequest(
        subject="custom", reason="Plan review", agent_id="A",
        review_kind="plan", plan="# My plan\n## Changes\nx",
    )
    seen = {}

    async def answerer():
        name, payload = await asyncio.wait_for(q.get(), timeout=2)
        seen["name"] = name
        seen["payload"] = payload
        rt.answer_approval(payload["id"], "allowed-once")

    task = asyncio.create_task(answerer())
    out = await rt.ask_browser(req)
    await task
    rt.bus.unsubscribe(q)
    assert seen["name"] == "approval"
    assert seen["payload"]["review_kind"] == "plan"
    assert seen["payload"]["plan"].startswith("# My plan")
    assert out == "allowed-once"


async def test_prompt_confirm_routes_to_pending_plan_review():
    """存在挂起的方案评审时，POST /api/prompt「确认」→ allowed-once，而非普通消息。"""
    ctx, agent, adapter = _world()
    from pyagent.plan.plugin import PlanPlugin

    PlanPlugin().apply(ctx, {})
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)
    svc = ctx.resolve("plan_mode")
    svc.consume_command(agent, "/plan")
    # 模拟挂起的评审请求
    from pyagent.approval.types import ApprovalRequest
    req = ApprovalRequest(subject="custom", reason="Plan review", review_kind="plan", plan="# P")
    fut = asyncio.get_running_loop().create_future()
    rt.pending_approvals[str(req.id)] = fut
    svc._pending_review_id[agent.session.id] = str(req.id)

    async with _client(app) as c:
        r = await c.post("/api/prompt", json={"text": "确认"})
        assert r.status_code == 202
        assert r.json()["status"] == "plan-approved"

    assert fut.done() and fut.result() == "allowed-once"
    await asyncio.sleep(0.05)
    users = [e for e in agent.session.log if e.type == "user/message"]
    # "确认" 没有作为普通用户消息进入历史
    assert all("确认" not in str(e.data) for e in users)


async def test_prompt_confirm_without_pending_review_is_rejected_with_notice():
    """没有挂起评审时「确认」不当作批准：只追加 plan/notice 提示。"""
    ctx, agent, adapter = _world()
    from pyagent.plan.plugin import PlanPlugin

    PlanPlugin().apply(ctx, {})
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)

    async with _client(app) as c:
        r = await c.post("/api/prompt", json={"text": "确认"})
        assert r.status_code == 202
        assert r.json()["status"] == "plan-no-review"

    await asyncio.sleep(0.05)
    notices = [e for e in agent.session.log if e.type == "plan/notice"]
    assert notices and "没有待批准的方案" in notices[-1].data.text


# ---------------------------------------------------------------------------
# 子代理：GET /api/subagents
# ---------------------------------------------------------------------------


async def test_subagents_endpoint_returns_direct_children():
    from pyagent.subagent.plugin import SubagentPlugin

    ctx, agent, adapter = _world()
    SubagentPlugin().apply(ctx, {})
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)
    svc = ctx.resolve("subagents")

    from pyagent.subagent.types import SUBAGENT_CATALOG_EVENT, SubagentCatalogData

    agent.session.append(SUBAGENT_CATALOG_EVENT, SubagentCatalogData(
        child_id="sub-1", label="worker", mode="continuable",
    ))

    async with _client(app) as c:
        r = await c.get("/api/subagents?agent=s1")
        assert r.status_code == 200
        rows = r.json()["subagents"]
        assert rows and rows[0]["id"] == "sub-1"
        assert rows[0]["label"] == "worker"
        assert rows[0]["status"] in ("running", "inactive")


async def test_subagents_endpoint_without_service_returns_empty():
    ctx, agent, adapter = _world()
    rt = WebRuntime(ctx, agent_id="s1")
    app = create_app(ctx, rt)
    async with _client(app) as c:
        r = await c.get("/api/subagents?agent=s1")
        assert r.status_code == 200
        assert r.json()["subagents"] == []
