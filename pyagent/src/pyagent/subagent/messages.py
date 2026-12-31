"""子代理模型可见消息构造（结算通知、相邻 agent 消息）。

对应 dsh: packages/subagent/subagent/src/continuation-messages.ts。
"""

from __future__ import annotations

from typing import Any

from pyagent.llm import TextBlock, UserMessage

from .types import SubagentResult

SETTLED_SOURCE = "subagent-settled"
AGENT_MESSAGE_SOURCE = "agent-message"


def _settlement_summary(child_id: str, stop_reason: str, continuable: bool) -> str:
    """结算通知的状态行（对应 dsh settlementSummary）。"""
    subject = f"Background subagent {child_id}"
    if stop_reason == "completed":
        if continuable:
            return f"{subject} finished and will do no further work unless you send it more."
        return f"{subject} finished. It cannot receive follow-up messages."
    if stop_reason == "aborted":
        return f"{subject} was stopped before it finished."
    if stop_reason == "max_tokens":
        return f"{subject} ran out of room before it finished."
    if stop_reason == "refusal":
        return f"{subject} declined the task."
    if stop_reason == "error":
        return f"{subject} failed before it finished."
    return f"{subject} ended abnormally ({stop_reason}) before it finished."


def _output_text_blocks(output: tuple[dict[str, Any], ...]) -> list[str]:
    """从子级输出块里只取非空文本块。"""
    texts: list[str] = []
    for block in output or ():
        if isinstance(block, dict) and block.get("type") == "text":
            t = block.get("text") or ""
            if t:
                texts.append(str(t))
        else:
            t = getattr(block, "text", None)
            if isinstance(t, str) and t:
                texts.append(t)
    return texts


def create_settlement_message(
    child_id: str,
    result: SubagentResult,
    *,
    continuable: bool = True,
) -> UserMessage:
    """构造注入父级的结算通知（用户角色，source=subagent-settled）。

    内容顺序对齐 dsh：状态行 → 关闭消息 → 结构化结果 → 诊断。
    """
    parts: list[str] = [_settlement_summary(child_id, result.stop_reason, continuable)]
    closing = _output_text_blocks(result.output)
    if closing:
        parts.append("Its closing message:")
        parts.extend(closing)
    else:
        parts.append("It left no closing message.")
    if result.structured is not None:
        import json

        parts.append(f"Structured result: {json.dumps(result.structured, ensure_ascii=False)}")
    if result.diagnostic:
        parts.append(str(result.diagnostic))
    text = "\n".join(parts)
    return UserMessage(content=(TextBlock(text=text),), source=SETTLED_SOURCE)


def create_agent_message(sender: Any, content: str) -> UserMessage:
    """构造相邻 agent 消息（source=agent-message，带发送者前缀）。"""
    sender_id = getattr(sender, "id", None) or str(sender)
    return UserMessage(
        content=(TextBlock(text=f"Agent {sender_id} sent a message: {content}"),),
        source=AGENT_MESSAGE_SOURCE,
    )


__all__ = [
    "SETTLED_SOURCE",
    "AGENT_MESSAGE_SOURCE",
    "create_settlement_message",
    "create_agent_message",
]
