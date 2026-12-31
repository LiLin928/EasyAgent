"""面向模型的子代理工具：subagent（M3）+ 控制工具（M4）+ guidance 段落。

对应 dsh: packages/subagent/tool-subagent 与 tool-subagent-control（合并简化）。
"""

from __future__ import annotations

import logging
from typing import Any

from pyagent.tools.types import ToolDefinition, ToolOutputDefinition

from .messages import AGENT_MESSAGE_SOURCE
from .types import (
    DEPTH_EXCEEDED,
    PROVIDER_REMOVED_EVENT,
    SUBAGENT_END_EVENT,
    SUBAGENT_START_EVENT,
    SubagentError,
    SubagentRequest,
)

logger = logging.getLogger(__name__)

GUIDANCE_TEXT = (
    "Start independent delegations with `subagent` together in one assistant message "
    "and continue useful work while they run."
)


def _text(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]


# ---------------------------------------------------------------------------
# subagent（委派）
# ---------------------------------------------------------------------------

def _subagent_description(inherits_parent_context: bool) -> str:
    if inherits_parent_context:
        return (
            "Delegate a task to a subagent that inherits this conversation: a child agent seeded "
            "with all completed turns so far (it does not see the current in-flight turn). Use "
            "this when the subtask builds on this conversation's context — a follow-up analysis, "
            "a review, a continuation — without consuming this conversation's context for the "
            "work itself. You receive its result, not its intermediate steps."
        )
    return (
        "Delegate a self-contained task to a subagent (a separate agent that works in its own "
        "context) to offload focused, independent work — research, a scoped implementation, an "
        "analysis — so it does not consume this conversation's context. The subagent returns "
        "its result, not its intermediate steps."
    )


def _prompt_description(inherits_parent_context: bool) -> str:
    if inherits_parent_context:
        return (
            "The task for the subagent. It already sees this conversation's completed turns, "
            "so build on them freely and state only what is new."
        )
    return (
        "The complete, self-contained task for the subagent. It does not share this "
        "conversation's context, so include everything it needs."
    )


def _make_subagent_tool(ctx: Any, svc: Any, *, provider_name: str, tool_name: str) -> ToolDefinition:
    provider = svc.get_provider(provider_name)
    inherits = bool(getattr(provider, "inherits_parent_context", False)) if provider is not None else False

    async def execute(args: Any, run_ctx: Any) -> Any:
        agent = getattr(run_ctx, "agent", None)
        session = getattr(agent, "session", None)
        args = args if isinstance(args, dict) else {}
        prompt = str(args.get("prompt") or "")
        if not prompt:
            raise ValueError("subagent requires a non-empty prompt")
        request = SubagentRequest(
            prompt=prompt,
            label=str(args.get("label") or ""),
            cwd=args.get("cwd"),
            max_depth=args.get("max_depth"),
            delivery="parent",
        )
        from .types import SubagentActivationSpec

        spec = SubagentActivationSpec(
            parent=agent,
            provider=provider_name,
            request=request,
            signal=getattr(run_ctx, "signal", None),
            delivery="parent",
        )
        try:
            activation = await svc.start_activation(spec)
        except SubagentError as exc:
            raise ValueError(str(exc)) from exc
        return {"kind": "activation", "subagent_id": activation.child_id}

    return ToolDefinition(
        name=tool_name,
        description=_subagent_description(inherits),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": _prompt_description(inherits)},
                "label": {"type": "string", "description": "Short label for this subagent."},
                "cwd": {"type": "string", "description": "Working directory; omit to inherit."},
                "max_depth": {"type": "integer", "minimum": 0,
                              "description": "Absolute delegation depth budget for the child."},
            },
            "required": ["prompt"],
        },
        output=ToolOutputDefinition(
            schema={
                "type": "object",
                "properties": {"kind": {"type": "string"}, "subagent_id": {"type": "string"}},
            },
            render=lambda _args, value: _text(
                f"started subagent {value.get('subagent_id', '')}" if isinstance(value, dict)
                else str(value)
            ),
        ),
        execute=execute,
        is_concurrency_safe=lambda _args: False,
    )


# ---------------------------------------------------------------------------
# 控制工具（M4）
# ---------------------------------------------------------------------------

def _make_send_message_tool(svc: Any) -> ToolDefinition:
    async def execute(args: Any, run_ctx: Any) -> Any:
        agent = getattr(run_ctx, "agent", None)
        args = args if isinstance(args, dict) else {}
        target = str(args.get("agent_id") or "")
        message = str(args.get("message") or "")
        if not target or not message:
            raise ValueError("send_message requires agent_id and message")
        try:
            mid = await svc.send_message(agent, target, message, getattr(run_ctx, "signal", None))
        except SubagentError as exc:
            raise ValueError(str(exc)) from exc
        return {"delivered": True, "message_id": mid}

    return ToolDefinition(
        name="send_message",
        description=(
            "Send a message to your direct parent or a direct subagent (adjacent agents). "
            "Running targets receive it at the next step boundary; idle targets start a turn. "
            "Returns a message id; the reply is not returned here."
        ),
        parameters={
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["agent_id", "message"],
        },
        output=ToolOutputDefinition(
            schema={"type": "object"},
            render=lambda args, _value: _text(f"message delivered to agent {args.get('agent_id')}"),
        ),
        execute=execute,
        is_concurrency_safe=lambda _args: False,
    )


def _make_interrupt_tool(svc: Any) -> ToolDefinition:
    async def execute(args: Any, run_ctx: Any) -> Any:
        agent = getattr(run_ctx, "agent", None)
        args = args if isinstance(args, dict) else {}
        target = str(args.get("agent_id") or "")
        if not target:
            raise ValueError("interrupt_agent requires agent_id")
        try:
            svc.interrupt(target, requester=agent)
        except SubagentError as exc:
            raise ValueError(str(exc)) from exc
        return {"interrupted": True, "agent_id": target}

    return ToolDefinition(
        name="interrupt_agent",
        description=(
            "Request an interrupt of one of your subagents' current turn; its inbox and "
            "descendants are preserved, and it can accept follow-up messages later."
        ),
        parameters={
            "type": "object",
            "properties": {"agent_id": {"type": "string"}},
            "required": ["agent_id"],
        },
        output=ToolOutputDefinition(
            schema={"type": "object"},
            render=lambda args, _value: _text(f"interrupt requested for agent {args.get('agent_id')}"),
        ),
        execute=execute,
        is_concurrency_safe=lambda _args: False,
    )


def _make_list_agents_tool(svc: Any) -> ToolDefinition:
    async def execute(args: Any, run_ctx: Any) -> Any:
        agent = getattr(run_ctx, "agent", None)
        session = getattr(agent, "session", None)
        rows = svc.list_children(getattr(session, "id", "")) if session is not None else []
        agents = svc.ctx.try_resolve("agents")
        lines: list[str] = []
        for entry in rows:
            child = agents.get(entry.id) if agents is not None else None
            # 只列调用方自己的直接子级（避免列出父级的历史子级）
            if child is not None and agents is not None and not agents.is_owned_by(entry.id, agent):
                continue
            status = getattr(child, "status", None) if child is not None else None
            status_text = status if status in ("running", "inactive") else ("inactive" if child is None else str(status))
            label = entry.label or ""
            lines.append(f"{entry.id} [{status_text}] — {label}")
        return {"lines": lines}

    return ToolDefinition(
        name="list_agents",
        description="List your direct continuable subagents with their current status.",
        parameters={"type": "object", "properties": {}},
        output=ToolOutputDefinition(
            schema={"type": "object"},
            render=lambda _args, value: _text(
                "\n".join(value.get("lines") or []) if isinstance(value, dict) and value.get("lines")
                else "(no subagents)"
            ),
        ),
        execute=execute,
        is_concurrency_safe=lambda _args: False,
    )


# ---------------------------------------------------------------------------
# 注册入口
# ---------------------------------------------------------------------------

def register_subagent_tools(ctx: Any, svc: Any) -> None:
    """注册 subagent / send_message / interrupt_agent / list_agents 工具与 guidance。"""
    tools = ctx.try_resolve("tools")
    if tools is None:
        return

    # subagent（spawn）
    try:
        tools.register(_make_subagent_tool(ctx, svc, provider_name="spawn", tool_name="subagent"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("register subagent tool failed: %s", exc)

    # fork 工具（provider 存在时）
    if svc.get_provider("fork") is not None:
        try:
            tools.register(_make_subagent_tool(ctx, svc, provider_name="fork", tool_name="subagent_fork"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("register subagent_fork tool failed: %s", exc)

    # 控制工具
    for factory in (_make_send_message_tool, _make_interrupt_tool, _make_list_agents_tool):
        try:
            tools.register(factory(svc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("register subagent control tool failed: %s", exc)

    # guidance 段落（系统提示，order = TOOL_SUBAGENT）
    prompt = ctx.try_resolve("system_prompt")
    if prompt is not None:
        try:
            from pyagent.prompt.types import SECTION_ORDERS, PromptSection

            prompt.section(PromptSection(
                name="subagent:guidance",
                order=SECTION_ORDERS.get("TOOL_SUBAGENT", 1300),
                text=lambda _c: GUIDANCE_TEXT,
            ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("register subagent guidance failed: %s", exc)

    # 深度校验：subagent 工具调用时若 max_depth 会导致超限 → Deny
    from pyagent.tools.types import Deny

    async def depth_guard(exec_: Any, nxt: Any) -> Any:
        name = getattr(exec_, "tool_name", "")
        if name not in ("subagent", "subagent_fork"):
            return await nxt()
        run_ctx = getattr(exec_, "run_ctx", None)
        agent = getattr(run_ctx, "agent", None) if run_ctx is not None else None
        if agent is None:
            return await nxt()
        args = getattr(exec_, "args", None) or {}
        requested = args.get("max_depth") if isinstance(args, dict) else None
        max_depth = svc.resolve_max_depth(requested)
        if max_depth is None:
            return await nxt()
        meta = getattr(agent, "meta", None) or {}
        try:
            depth = int(meta.get("delegation_depth") or 0)
        except (TypeError, ValueError):
            depth = 0
        if depth + 1 > max_depth:
            return Deny(reason=f"delegation depth {depth + 1} exceeds maxDepth {max_depth}")
        return await nxt()

    ctx.on("tools/pre-execute", depth_guard)

    # provider 生命周期：removed 时注销对应工具（简化：仅记录）
    def on_provider_removed(name: str) -> None:
        if isinstance(name, str):
            logger.info("subagent provider removed: %s", name)

    ctx.on(PROVIDER_REMOVED_EVENT, on_provider_removed)


__all__ = ["register_subagent_tools", "GUIDANCE_TEXT"]
