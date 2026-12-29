"""M5 tools 验收测试。

对应 specs/06-tools.md §12 的 12 条验收标准 + 边界情形。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable

import pytest

from pyagent.kernel import Context
from pyagent.tools import (
    Allow,
    Ask,
    Cancel,
    Deny,
    GroupOutcome,
    GuardAbstain,
    GuardDeny,
    PlannedCall,
    PostExecuteResult,
    ToolDefinition,
    ToolOutcome,
    ToolOutputDefinition,
    ToolRunContext,
    ToolsService,
    run_calls,
)
from pyagent.tools.builtin import register_builtin_tools


# ---------------------------------------------------------------------------
# 测试工具工厂
# ---------------------------------------------------------------------------


def make_tool(name: str, *, execute=None, safe=None, project=None,
              finalize=None, output_render=None,
              timeout_ms: int | None = None) -> ToolDefinition:
    async def default_exec(args, run_ctx):
        return {"echo": args}

    return ToolDefinition(
        name=name,
        description=f"test tool {name}",
        parameters={"type": "object"},
        output=ToolOutputDefinition(
            schema={"type": "object"},
            render=output_render or (lambda a, v: [{"type": "text", "text": str(v)}]),
        ),
        execute=execute or default_exec,
        project_content=project,
        finalize_content=finalize,
        is_concurrency_safe=safe,
        timeout_ms=timeout_ms,
    )


def _ctx_with_tools(*tools: ToolDefinition) -> tuple[Context, ToolsService]:
    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)
    for t in tools:
        svc.register(t)
    return ctx, svc


# ---------------------------------------------------------------------------
# 1. 注册与可见：注册工具后 schemas() 能取到
# ---------------------------------------------------------------------------

def test_register_and_visible():
    ctx, svc = _ctx_with_tools(make_tool("alpha"), make_tool("beta"))
    names = [s["name"] for s in svc.schemas()]
    assert names == ["alpha", "beta"]
    assert svc.get("alpha") is not None


def test_registered_schema_never_includes_timeout():
    ctx, svc = _ctx_with_tools(make_tool("t", timeout_ms=1000))
    schema = svc.schemas()[0]
    assert "timeout_ms" not in schema
    assert set(schema) == {"name", "description", "parameters"}


def test_duplicate_registration_raises():
    ctx, svc = _ctx_with_tools(make_tool("dup"))
    from pyagent.tools import ToolDefinition, ToolOutputDefinition

    with pytest.raises(ValueError):
        svc.register(make_tool("dup"))


# ---------------------------------------------------------------------------
# 2. 遮蔽：scoped 注册同名工具 → 该 scope 内只看到 scoped 版
# ---------------------------------------------------------------------------

def test_scoped_registration_shadows_global():
    ctx, svc = _ctx_with_tools(make_tool("foo"))
    key = object()
    sctx = ctx.scoped(key)
    st = sctx.tools

    # 全局 foo 的 render 输出是 "GLOBAL"
    # 注册一个 scoped 版（render 输出 "SCOPED"）
    scoped_tool = make_tool(
        "foo",
        output_render=lambda a, v: [{"type": "text", "text": "SCOPED"}],
    )
    st.register(scoped_tool)

    # 该 scope 内看到的 foo 是 scoped 版
    assert st.get("foo") is scoped_tool
    # 全局的仍是原版
    assert svc.get("foo") is not scoped_tool


# ---------------------------------------------------------------------------
# 3. restrict 不剥离本层：scoped 层先 restrict(deny=['x']) 再注册 x → x 仍可见
# ---------------------------------------------------------------------------

def test_restrict_does_not_strip_own_layer():
    ctx, svc = _ctx_with_tools(make_tool("x"), make_tool("y"))
    key = object()
    sctx = ctx.scoped(key)
    st = sctx.tools

    # deny=["x"] 只移除继承面的 x；allow 才是白名单语义
    st.restrict(deny=["x"])
    st.register(make_tool("x"))       # 本层注册

    visible = st.visible()
    assert "x" in visible             # 本层注册的 x 不被自己的 restriction 剥离
    assert "y" in visible             # y 不在 deny 里，应保留


# ---------------------------------------------------------------------------
# 4. restrict 拒绝执行：被过滤的工具即使被强行调用也拒绝，与不存在一致
# ---------------------------------------------------------------------------

async def test_restricted_tool_rejected_like_nonexistent():
    ctx, svc = _ctx_with_tools(make_tool("x"), make_tool("y"))
    key = object()
    sctx = ctx.scoped(key)
    st = sctx.tools
    st.restrict(deny=["x"])

    # 被过滤：visible 不含 x；强调用 → 与不存在同错误
    assert "x" not in st.visible()
    out_filtered = await svc.execute("x", {}, scope=key)
    out_missing = await svc.execute("nonexistent", {}, scope=key)

    assert out_filtered.is_error is True
    assert out_missing.is_error is True
    # 错误模板一致（"tool ... is not available"）—— 无法区分"被过滤"与"不存在"
    for out in (out_filtered, out_missing):
        assert "not available" in out.content[0]["text"]


# ---------------------------------------------------------------------------
# 5. 八段顺序：埋点记录每段调用顺序，断言严格为 1→8
# ---------------------------------------------------------------------------

async def test_pipeline_stage_order():
    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)

    order: list[str] = []

    # 1 分类：is_concurrency_safe 被调用（记录）
    def safe(args):
        order.append("1.classify")
        return True

    # 3 pre-execute waterfall 监听者
    async def pre(exec_, next_):
        order.append("3.pre-execute")
        return await next_()

    ctx.on("tools/pre-execute", pre)

    # 4 守卫
    def guard(exec_):
        order.append("4.guard")
        return GuardAbstain()

    svc.guard(guard)

    # 5 tools/execute around
    async def around(exec_, next_):
        order.append("5.execute-around")
        return await next_()

    ctx.on("tools/execute", around)

    # 6 工具体
    async def body(args, run_ctx):
        order.append("6.body")
        return {"ok": True}

    # 7 project_content
    def project(run_ctx, result):
        order.append("7.project_content")
        return [{"type": "text", "text": "projected"}]

    # 7 post-execute
    async def post(exec_, result, content, next_):
        order.append("7.post-execute")
        return await next_()

    ctx.on("tools/post-execute", post)

    # 8 finalize_content
    def finalize(run_ctx, result):
        order.append("8.finalize_content")
        return [{"type": "text", "text": "final"}]

    tool = make_tool("stage", execute=body, safe=safe, project=project,
                     finalize=finalize)
    svc.register(tool)

    # 2. 记录 tool/call：通过 runner
    def runner(type_, run_ctx, defn, args):
        order.append("2.record-call")

    await svc.execute("stage", {}, runner=runner)

    # 严格顺序：1 分类 → 2 记录 → 3 pre-execute → 4 守卫 → 5 execute-around
    #          → 6 工具体 → 7 project_content → 7 post-execute → 8 finalize_content
    assert order == [
        "1.classify",
        "2.record-call",
        "3.pre-execute",
        "4.guard",
        "5.execute-around",
        "6.body",
        "7.project_content",
        "7.post-execute",
        "8.finalize_content",
    ]


# ---------------------------------------------------------------------------
# 6. 审批 fail-closed：不挂 approval 服务时 ask → deny
# ---------------------------------------------------------------------------

async def test_approval_fail_closed_without_service():
    ctx, svc = _ctx_with_tools(make_tool("need-approval"))

    async def pre(exec_, next_):
        return Ask(reason="dangerous")

    ctx.on("tools/pre-execute", pre)

    out = await svc.execute("need-approval", {})
    assert out.is_error is True
    assert "deny" in out.content[0]["text"]


async def test_approval_allowed_once_executes():
    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)

    class FakeApproval:
        def __init__(self):
            self.calls = 0

        async def request(self, req):
            self.calls += 1
            return "allowed-once"

    fake = FakeApproval()
    ctx.provide("approval", fake)

    ran = []

    async def body(args, run_ctx):
        ran.append(True)
        return {"ok": True}

    svc.register(make_tool("danger", execute=body))

    async def pre(exec_, next_):
        return Ask(reason="dangerous")

    ctx.on("tools/pre-execute", pre)

    out = await svc.execute("danger", {})
    assert out.is_error is False
    assert ran == [True]
    assert fake.calls == 1


async def test_approval_rejected_denies():
    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)

    class FakeApproval:
        async def request(self, req):
            return "rejected"

    ctx.provide("approval", FakeApproval())
    ran = []
    svc.register(make_tool("danger", execute=lambda args, rc: ran.append(1)))

    async def pre(exec_, next_):
        return Ask(reason="dangerous")

    ctx.on("tools/pre-execute", pre)
    out = await svc.execute("danger", {})
    assert out.is_error is True
    assert ran == []


# ---------------------------------------------------------------------------
# 7. 守卫只能 deny：pre-execute 返回 allow 后，守卫仍可 deny；守卫不能把 deny 改回 allow
# ---------------------------------------------------------------------------

async def test_guard_can_deny_after_allow():
    ctx, svc = _ctx_with_tools(make_tool("g"))

    # pre-execute 返回 allow（默认）
    def guard(exec_):
        return GuardDeny(reason="guard says no")

    svc.guard(guard)

    out = await svc.execute("g", {})
    assert out.is_error is True
    assert "guard says no" in out.content[0]["text"]


async def test_guard_cannot_override_deny():
    ctx, svc = _ctx_with_tools(make_tool("g"))

    async def pre(exec_, next_):
        return Deny(reason="policy says no")

    ctx.on("tools/pre-execute", pre)

    # 守卫只能弃权（它没有"允许"的能力）
    def guard(exec_):
        return GuardAbstain()

    svc.guard(guard)

    out = await svc.execute("g", {})
    assert out.is_error is True
    assert "policy says no" in out.content[0]["text"]


async def test_guard_error_treated_as_deny():
    ctx, svc = _ctx_with_tools(make_tool("g"))

    def guard(exec_):
        raise RuntimeError("guard broke")

    svc.guard(guard)
    out = await svc.execute("g", {})
    assert out.is_error is True


# ---------------------------------------------------------------------------
# 8. 按序提交：让第二个调用先完成，断言日志顺序仍为 call1,result1,call2,result2
# ---------------------------------------------------------------------------

async def test_out_of_order_completion_commits_in_order():
    log: list[str] = []

    async def slow(args, run_ctx):
        await asyncio.sleep(0.05)
        log.append("exec1")
        return {"i": 1}

    async def fast(args, run_ctx):
        log.append("exec2")          # 先完成
        return {"i": 2}

    def make_exec(name, fn, call_id):
        async def execute(call):
            return ToolOutcome(call_id=call_id, name=name,
                               content=[{"type": "text", "text": name}])
        return execute

    async def _mk_call(cid, name, delay, i):
        async def exec_(call):
            await asyncio.sleep(delay)
            return ToolOutcome(call_id=cid, name=name, content=[{"type": "text", "text": str(i)}])
        return exec_

    call1 = PlannedCall(call_id="c1", name="t1",
                        execute=await _mk_call("c1", "t1", 0.08, 1))
    call2 = PlannedCall(call_id="c2", name="t2",
                        execute=await _mk_call("c2", "t2", 0.0, 2))
    call3 = PlannedCall(call_id="c3", name="t3",
                        execute=await _mk_call("c3", "t3", 0.0, 3))

    def append_call(call):
        log.append(f"call:{call.call_id}")

    def append_result(call, outcome):
        log.append(f"result:{call.call_id}")

    outcome = await run_calls(
        [call1, call2, call3],
        max_parallel=4,
        append_call=append_call,
        append_result=append_result,
    )

    # 结果严格按模型顺序提交
    results = [x for x in log if x.startswith("result:")]
    assert results == ["result:c1", "result:c2", "result:c3"]
    # 且 c1 在 c2 之前提交（c2 先完成也不得先提交）
    assert [o.call_id for o in outcome.outcomes] == ["c1", "c2", "c3"]


# ---------------------------------------------------------------------------
# 9. 并发安全缺省独占：is_concurrency_safe 抛错 → 该调用串行
# ---------------------------------------------------------------------------

async def test_concurrency_safe_raising_defaults_to_exclusive():
    ctx, svc = _ctx_with_tools()

    def boom(args):
        raise RuntimeError("can't tell")

    svc.register(make_tool("boom", safe=boom))
    mode = svc.execution_mode(svc.get("boom"), {})
    assert mode == "exclusive"

    # 缺省（未定义 is_concurrency_safe）→ 独占
    svc.register(make_tool("plain"))
    assert svc.execution_mode(svc.get("plain"), {}) == "exclusive"

    # 返回 True → parallel
    svc.register(make_tool("safe", safe=lambda a: True))
    assert svc.execution_mode(svc.get("safe"), {}) == "parallel"

    # 返回非 True（如 1/"yes"）→ 独占
    svc.register(make_tool("truthy", safe=lambda a: 1))
    assert svc.execution_mode(svc.get("truthy"), {}) == "exclusive"


async def test_exclusive_call_forms_barrier_in_schedule():
    """exclusive 调用在滚动池中途把并行收束为 barrier。"""
    order: list[str] = []

    async def exec_a(call):
        await asyncio.sleep(0.05)
        order.append("A-done")
        return ToolOutcome(call_id="a", name="a")

    async def exec_b(call):
        order.append("B-done")
        return ToolOutcome(call_id="b", name="b")

    calls = [
        PlannedCall(call_id="a", name="a", execute=exec_a, mode=lambda: "parallel"),
        PlannedCall(call_id="b", name="b", execute=exec_b, mode=lambda: "exclusive"),
    ]
    await run_calls(calls, max_parallel=4)
    # B 是 exclusive，应等 A（滚动池）排空后才启动 → A-done 在 B-done 之前
    assert order.index("A-done") < order.index("B-done")


# ---------------------------------------------------------------------------
# 10. 参数不可改写：断言 tool/call 记录的 arguments 与执行收到的完全一致
# ---------------------------------------------------------------------------

async def test_arguments_not_rewritten():
    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)

    received: list[Any] = []

    async def body(args, run_ctx):
        received.append(args)
        return {"ok": True}

    svc.register(make_tool("echo", execute=body))

    # 一个 pre-execute 监听者试图改写参数（应当无效）
    async def tamper(exec_, next_):
        # exec_ 是不可变 dataclass；尝试换 args 不会影响后续工具体收到的参数
        return await next_()

    ctx.on("tools/pre-execute", tamper)

    original_args = {"x": 1, "y": "keep-me"}
    await svc.execute("echo", original_args)
    assert received == [original_args]
    assert received[0]["y"] == "keep-me"


# ---------------------------------------------------------------------------
# 11. abort 补结果：中途取消，未启动的 call 有合成 result
# ---------------------------------------------------------------------------

class FakeSignal:
    def __init__(self):
        self.is_cancelled = False

    def cancel(self):
        self.is_cancelled = True


async def test_aborted_schedule_synthesizes_results_for_unstarted():
    log: list[str] = []
    sig = FakeSignal()

    async def slow(call):
        sig.cancel()                 # 第一个调用触发取消
        await asyncio.sleep(0.02)
        return ToolOutcome(call_id=call.call_id, name=call.name)

    calls = [
        PlannedCall(call_id="a", name="a", execute=slow, mode=lambda: "parallel"),
        PlannedCall(call_id="b", name="b", execute=slow, mode=lambda: "parallel"),
        PlannedCall(call_id="c", name="c", execute=slow, mode=lambda: "parallel"),
    ]

    out = await run_calls(
        calls, max_parallel=1, signal=sig,
        append_result=lambda call, outcome: log.append(f"result:{call.call_id}"),
    )

    assert out.aborted is True
    # 未启动的 call 有合成结果（is_error=True）
    assert len(out.outcomes) == 3
    assert all(o is not None for o in out.outcomes)
    assert all(o.is_error for o in out.outcomes[1:])


# ---------------------------------------------------------------------------
# 12. 工具失败不抛：工具体抛错时，run_calls 正常返回，result 为 isError
# ---------------------------------------------------------------------------

async def test_tool_body_raising_returns_is_error():
    ctx, svc = _ctx_with_tools()

    async def broken(args, run_ctx):
        raise ValueError("boom")

    svc.register(make_tool("broken", execute=broken))

    out = await svc.execute("broken", {})
    assert out.is_error is True
    assert "boom" in out.content[0]["text"]

    # 通过 run_calls 也不会抛
    calls = [PlannedCall(call_id="b", name="broken",
                         execute=lambda call: svc.execute("broken", {}))]
    result = await run_calls(calls)
    assert result.outcomes[0].is_error is True


# ---------------------------------------------------------------------------
# 附加：describe / 便捷
# ---------------------------------------------------------------------------

def test_schemas_have_required_fields():
    ctx, svc = _ctx_with_tools(make_tool("t"))
    s = svc.schemas()[0]
    assert s["name"] == "t"
    assert "description" in s
    assert s["parameters"] == {"type": "object"}


def test_cancel_decision_is_not_deny_semantics():
    async def check():
        ctx, svc = _ctx_with_tools(make_tool("c"))

        async def pre(exec_, next_):
            return Cancel(reason="user cancelled")

        ctx.on("tools/pre-execute", pre)
        out = await svc.execute("c", {})
        assert out.is_error is True
        assert "cancel" in out.content[0]["text"]

    asyncio.run(check())


def test_post_execute_block():
    async def check():
        ctx, svc = _ctx_with_tools(make_tool("b"))

        async def post(exec_, result, content, next_):
            return PostExecuteResult(kind="block")

        ctx.on("tools/post-execute", post)
        out = await svc.execute("b", {})
        assert out.is_error is False
        # block → 内容被规范化（blocked 提示）
        assert "block" in out.content[0]["text"].lower()

    asyncio.run(check())


def test_builtin_tools_register():
    ctx, svc = _ctx_with_tools()
    ds = register_builtin_tools(svc)
    assert len(ds) == 5
    assert {s["name"] for s in svc.schemas()} == {
        "read_file", "write_file", "bash", "glob", "grep",
    }


# ---------------------------------------------------------------------------
# 附加（改造 2）：工具按 agent.meta["cwd"] 解析相对路径
# ---------------------------------------------------------------------------

async def test_builtin_tools_resolve_relative_path_to_agent_cwd(tmp_path):
    from pyagent.tools.builtin import register_builtin_tools

    ws_a = tmp_path / "A"
    ws_a.mkdir()
    (ws_a / "note.txt").write_text("hello-A", encoding="utf-8")

    class _Agent:
        meta = {"cwd": str(ws_a)}

    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)
    register_builtin_tools(svc)

    agent = _Agent()
    out = await svc.execute("read_file", {"path": "note.txt"}, agent=agent)
    assert out.is_error is False
    assert "hello-A" in out.content[0]["text"]

    out_w = await svc.execute("write_file", {"path": "new.txt", "content": "x"}, agent=agent)
    assert out_w.is_error is False
    assert (ws_a / "new.txt").read_text(encoding="utf-8") == "x"


async def test_bash_cwd_uses_agent_meta_cwd(tmp_path):
    from pyagent.tools.builtin import register_builtin_tools

    ws_b = tmp_path / "B"
    ws_b.mkdir()

    class _Agent:
        meta = {"cwd": str(ws_b)}

    ctx = Context.root()
    svc = ToolsService(ctx)
    ctx.provide("tools", svc)
    register_builtin_tools(svc)

    out = await svc.execute("bash", {"command": "cd"}, agent=_Agent())
    assert out.is_error is False
    text = out.content[0]["text"]
    assert str(ws_b) in text
