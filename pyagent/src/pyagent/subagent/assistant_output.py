"""子级最终输出选择（纯函数）。

对应 dsh: packages/subagent/subagent/src/assistant-output.ts。

规则：
1. 取最后一次**非空**的 ``assistant/message`` 的 content 块；
2. 没有这样的消息时，用累计的 assistant 文本流（``assistant/message`` 与
   ``assistant/attempt`` 的 stream 文本）；
3. 都没有 → 空元组。

注意：content 为空的 assistant 消息（如只有 usage 的 max-tokens 消息）
不会覆盖更早的输出。
"""

from __future__ import annotations

from typing import Any, Iterable


def _block_text(block: Any) -> str:
    """取一个内容块的文本（兼容 dict 与 dataclass；非 text 返回空串）。"""
    if isinstance(block, dict):
        if block.get("type") == "text":
            return str(block.get("text") or "")
        return ""
    if getattr(block, "type", None) == "text":
        return str(getattr(block, "text", "") or "")
    return ""


def _message_content(msg: Any) -> tuple[Any, ...]:
    """取 AssistantMessage.data 的 content 元组（兼容 dict/dataclass）。"""
    if msg is None:
        return ()
    if isinstance(msg, dict):
        c = msg.get("content") or ()
        return tuple(c) if isinstance(c, (list, tuple)) else ()
    c = getattr(msg, "content", None)
    return tuple(c) if isinstance(c, (list, tuple)) else ()


def _stream_text(stream: Any) -> str:
    """把 message.stream 的流式记录拼成文本（兼容多种形态）。"""
    if not stream:
        return ""
    out: list[str] = []
    try:
        for item in stream:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("delta") or ""
                if isinstance(t, str) and t:
                    out.append(t)
            else:
                t = getattr(item, "text", None) or getattr(item, "delta", None)
                if isinstance(t, str) and t:
                    out.append(t)
    except Exception:  # noqa: BLE001
        return "".join(out)
    return "".join(out)


def final_assistant_output(events: Iterable[Any]) -> tuple[dict[str, Any], ...]:
    """从事件序列选择子级最终输出（返回 `dict` 内容块元组）。"""
    last_non_empty: tuple[Any, ...] | None = None
    text_parts: list[str] = []

    for ev in events:
        etype = getattr(ev, "type", None)
        if etype not in ("assistant/message", "assistant/attempt"):
            continue
        data = getattr(ev, "data", None)
        msg = getattr(data, "message", None) if not isinstance(data, dict) else data.get("message")
        if etype == "assistant/message":
            content = _message_content(msg)
            if content:
                last_non_empty = content
        # 累计文本流：message 的 stream 或 attempt 的 stream
        stream = getattr(data, "stream", None) if not isinstance(data, dict) else data.get("stream")
        if stream:
            text = _stream_text(stream)
            if text:
                text_parts.append(text)

    if last_non_empty is not None:
        return tuple(_to_dict_block(b) for b in last_non_empty)

    joined = "".join(text_parts)
    if joined:
        return ({"type": "text", "text": joined},)
    return ()


def _to_dict_block(block: Any) -> dict[str, Any]:
    """把内容块统一成 JSON 可序列化的 dict（text 块保留文本，其它块尽量原样）。"""
    if isinstance(block, dict):
        return dict(block)
    btype = getattr(block, "type", None)
    if btype == "text":
        return {"type": "text", "text": str(getattr(block, "text", "") or "")}
    # 其它块（reasoning / tool-call 等）映射为 dict（尽量保留字段）
    out: dict[str, Any] = {"type": btype}
    for key in ("text", "id", "name", "arguments"):
        if hasattr(block, key):
            out[key] = getattr(block, key)
    return out


__all__ = ["final_assistant_output"]
