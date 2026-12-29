"""BlockAssembler —— 把交错的 StreamChunk 归位成最终 ContentBlock 列表。

对应 dsh: packages/llm/llm/src/assembler.ts。

- ``index`` 关联交错 delta：文本/推理/工具参数按 index 归位
- ``block-end`` 自带完整块（适配器若能自己拼好）；否则由本组装器拼
- 工具参数**不解析**：保持原始 JSON 字符串，由 tools 层负责解析
"""

from __future__ import annotations

from typing import Any

from .types import (
    BlockEnd,
    BlockStart,
    ContentBlock,
    ReasoningBlock,
    ReasoningDelta,
    StreamChunk,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    UsageChunk,
    Finish,
)


class BlockAssembler:
    """把流式 chunk 组装成完整块（对应 dsh ``BlockAssembler``）。"""

    def __init__(self) -> None:
        """初始化块组装器（按 index 保存未完成块）。"""
        self._blocks: dict[int, dict[str, Any]] = {}
        self.finished: bool = False
        self.reason: str | None = None
        self.error: Any = None
        self.usage: Any = None

    def accept(self, chunk: StreamChunk) -> None:
        """吸收一个 chunk。"""
        if chunk.type == "block-start":
            self._blocks[chunk.index] = {"type": chunk.block_type, "text": ""}
        elif chunk.type == "text-delta":
            b = self._blocks.get(chunk.index)
            if b is None:
                # 未收到 block-start 时隐式创建 text 块（适配器可省略 block-start）
                b = {"type": "text", "text": ""}
                self._blocks[chunk.index] = b
            if b["type"] == "text":
                b["text"] += chunk.text
        elif chunk.type == "reasoning-delta":
            b = self._blocks.get(chunk.index)
            if b is None:
                b = {"type": "reasoning", "text": ""}
                self._blocks[chunk.index] = b
            if b["type"] == "reasoning":
                b["text"] += chunk.text
        elif chunk.type == "tool-call-delta":
            b = self._blocks.get(chunk.index)
            if b is None:
                b = {"type": "tool-call", "arguments": "", "id": "", "name": ""}
                self._blocks[chunk.index] = b
            if b["type"] == "tool-call":
                b["arguments"] = b.get("arguments", "") + chunk.arguments_delta
                if chunk.id:
                    b["id"] = chunk.id
                if chunk.name:
                    b["name"] = chunk.name
        elif chunk.type == "block-end":
            if chunk.block is not None:
                self._blocks[chunk.index] = chunk.block
        elif chunk.type == "usage":
            self.usage = chunk.usage
        elif chunk.type == "finish":
            self.finished = True
            self.reason = chunk.reason
            self.error = chunk.error

    def finish(self) -> tuple[list[ContentBlock], str]:
        """产出 (blocks, reason)。

        未收到 finish 时 reason 为 ``None`` 的边界：调用方应先确认 ``finished``。
        """
        blocks = [self._complete(v) for _, v in sorted(self._blocks.items())]
        return blocks, (self.reason or "stop")

    def _complete(self, b: dict[str, Any] | ContentBlock) -> ContentBlock:
        """把中间态 dict 变成完整 ContentBlock；已是 block 原样返回。"""
        if isinstance(b, ContentBlock):
            return b
        t = b.get("type")
        if t == "text":
            return TextBlock(text=b.get("text", ""))
        if t == "reasoning":
            return ReasoningBlock(text=b.get("text", ""))
        if t == "tool-call":
            return ToolCallBlock(
                id=b.get("id", ""),
                name=b.get("name", ""),
                arguments=b.get("arguments", ""),
            )
        return TextBlock(text=b.get("text", ""))
