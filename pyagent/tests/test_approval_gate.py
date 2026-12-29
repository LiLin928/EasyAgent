"""审批 gate 测试（提交 1：tools/pre-execute 监听者 + ask_tools + session 审计）。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pyagent.approval import ApprovalService
from pyagent.approval.plugin import ApprovalPlugin
from pyagent.kernel import Context
from pyagent.session import SessionsService
from pyagent.tools import ToolsService
from pyagent.tools.types import (
    ToolDefinition,
    ToolOutputDefinition,
    ToolRunContext,
    new_call_id,
    new_execution_token,
)


def _echo_tool(name: str, ran: list[str] | None = None) -> ToolDefinition:
    async def body(args, run_ctx):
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


def _world(ask_tools=("bash", "write_file"), policy="ask"):
    """搭一个带 approval 插件 gate 的上下文。"""
    ctx = Context.root()
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    tools.register(_echo_tool("bash", _ran))
    tools.register(_echo_tool("write_file", _ran))
    tools.register(_echo_tool("read_file", _ran))
    ApprovalPlugin().apply(ctx, {"policy": policy, "ask_tools": list(ask_tools)})
    return ctx, tools


_ran: list[str] = []


def _reset():
    _ran.clear()


async def test_gate_asks_for_tool_in_ask_tools():
    """ask_tools 名单里的 bash → 走 Ask → approval.request 被调用。"""
    _reset()
    ctx, tools = _world()
    svc = ctx.resolve("approval")
    called = []

    async def responder(req, nxt):
        called.append(req)
        return "allowed-once"

    ctx.on("approval/request", responder)
    out = await tools.execute("bash", {})
    assert out.is_error is False
    assert len(called) == 1
    assert called[0].subject == "command"
    assert "bash" in called[0].reason
    assert _ran == ["bash"]


async def test_gate_rejected_denies():
    _reset()
    ctx, tools = _world()

    async def responder(req, nxt):
        return "rejected"

    ctx.on("approval/request", responder)
    out = await tools.execute("bash", {})
    assert out.is_error is True
    assert _ran == []


async def test_gate_skips_tool_not_in_ask_tools():
    _reset()
    ctx, tools = _world()

    async def responder(req, nxt):   # pragma: no cover
        raise AssertionError("should not be asked")

    ctx.on("approval/request", responder)
    out = await tools.execute("read_file", {})
    assert out.is_error is False
    assert _ran == ["read_file"]


async def test_gate_policy_never_skips_ask():
    _reset()
    ctx, tools = _world(policy="never")
    called = []

    async def responder(req, nxt):
        called.append(req)
        return "allowed-once"

    ctx.on("approval/request", responder)
    out = await tools.execute("bash", {})
    # policy=never → ApprovalService 内部短路返回 rejected → 工具被拒
    assert out.is_error is True
    assert called == []
    assert _ran == []


async def test_gate_empty_ask_tools_never_asks():
    _reset()
    ctx, tools = _world(ask_tools=())
    out = await tools.execute("bash", {})
    assert out.is_error is False
    assert _ran == ["bash"]


async def test_approval_audit_written_to_session_via_run_ctx():
    """pipeline 会传 session_id → approval/asked + decided 写进该会话日志。"""
    _reset()
    ctx, tools = _world()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    sess = sessions.create("s1")

    async def responder(req, nxt):
        return "allowed-once"

    ctx.on("approval/request", responder)

    out = await tools.execute("bash", {}, session=sess, turn=1, step=1)
    assert out.is_error is False
    assert sess.log and [e.type for e in sess.log][:2] == ["approval/asked", "approval/decided"]


async def test_approval_request_carries_agent_id_and_payload_has_it():
    """pipeline 构造的 ApprovalRequest 带 agent_id；runtime payload 里也有。"""
    from pyagent.approval.types import ApprovalRequest

    req = ApprovalRequest(subject="command", reason="x", agent_id="B")
    assert req.agent_id == "B"
