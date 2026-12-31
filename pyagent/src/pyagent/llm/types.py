"""LLM 对话词汇表（ContentBlock / Message / TokenUsage / StreamChunk / LlmFailure / RetryPolicy）。

对应 dsh: packages/llm/llm/src/types.ts。

**原始 chunk 协议**：适配器只要发格式正确的 ``StreamChunk``，
块组装不是适配器的职责（由 ``BlockAssembler`` 统一处理）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

# ---------------------------------------------------------------------------
# 品牌类型（Python 用 NewType 近似 dsh 的 branded type）
# ---------------------------------------------------------------------------
from typing import NewType

ToolCallId = NewType("ToolCallId", str)


# ---------------------------------------------------------------------------
# ContentBlock：判别联合（对应 dsh: ContentBlockMap）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextBlock:
    type: Literal["text"] = "text"
    text: str = ""


@dataclass(frozen=True)
class ReasoningBlock:
    type: Literal["reasoning"] = "reasoning"
    text: str = ""


@dataclass(frozen=True)
class ImageBlock:
    type: Literal["image"] = "image"
    media_type: str = ""
    data: str = ""          # base64


@dataclass(frozen=True)
class ToolCallBlock:
    type: Literal["tool-call"] = "tool-call"
    id: str = ""
    name: str = ""
    arguments: str = ""     # 原始 JSON 字符串，不解析


ContentBlock = TextBlock | ReasoningBlock | ImageBlock | ToolCallBlock


# ---------------------------------------------------------------------------
# Message
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserMessage:
    role: Literal["user"] = "user"
    content: tuple[Any, ...] = ()
    # 区分：真人输入 / 注入上下文 / 目标续跑 / 子代理结算通知 / 相邻 agent 消息
    source: Literal["human", "injected", "goal", "subagent-settled", "agent-message"] = "human"


@dataclass(frozen=True)
class SystemMessage:
    role: Literal["system"] = "system"
    content: tuple[Any, ...] = ()


@dataclass(frozen=True)
class AssistantMessage:
    role: Literal["assistant"] = "assistant"
    content: tuple[Any, ...] = ()
    interrupted: bool | None = None


@dataclass(frozen=True)
class ToolResultMessage:
    role: Literal["tool"] = "tool"
    tool_call_id: str = ""
    content: tuple[Any, ...] = ()
    is_error: bool | None = None


Message = UserMessage | SystemMessage | AssistantMessage | ToolResultMessage


# ---------------------------------------------------------------------------
# TokenUsage：计数互斥（关键坑：DeepSeek 的 prompt_tokens 把缓存命中折进总数）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    cache_read_tokens: int = 0      # 其中命中缓存的部分（input_tokens 的子集）
    cache_write_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


# ---------------------------------------------------------------------------
# StreamChunk：原始协议
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlockStart:
    type: Literal["block-start"] = "block-start"
    index: int = 0
    block_type: str = ""


@dataclass(frozen=True)
class TextDelta:
    type: Literal["text-delta"] = "text-delta"
    index: int = 0
    text: str = ""


@dataclass(frozen=True)
class ReasoningDelta:
    type: Literal["reasoning-delta"] = "reasoning-delta"
    index: int = 0
    text: str = ""


@dataclass(frozen=True)
class ToolCallDelta:
    type: Literal["tool-call-delta"] = "tool-call-delta"
    index: int = 0
    id: str = ""
    name: str | None = None
    arguments_delta: str = ""


@dataclass(frozen=True)
class BlockEnd:
    type: Literal["block-end"] = "block-end"
    index: int = 0
    block: Any = None       # ContentBlock | None


@dataclass(frozen=True)
class UsageChunk:
    type: Literal["usage"] = "usage"
    usage: TokenUsage | None = None


@dataclass(frozen=True)
class Finish:
    type: Literal["finish"] = "finish"
    reason: str = "stop"
    error: "LlmFailure | None" = None


StreamChunk = (BlockStart | TextDelta | ReasoningDelta | ToolCallDelta
               | BlockEnd | UsageChunk | Finish)


# ---------------------------------------------------------------------------
# 错误归一化（对应 dsh: LlmFailure）
# ---------------------------------------------------------------------------

FailureCode = Literal[
    "RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT",
    "EMPTY_RESPONSE", "CONTEXT_WINDOW_EXCEEDED", "INVALID_REQUEST",
    "NO_ADAPTER", "ABORTED", "UNKNOWN",
]


@dataclass(frozen=True)
class LlmFailure:
    code: str
    status: int | None = None
    error_chain: str | None = None


# ---------------------------------------------------------------------------
# 重试策略：定义在 llm，执行在 agent（对应 dsh: llm/src/retry-policy.ts）
# ---------------------------------------------------------------------------

RETRYABLE_CODES: frozenset[str] = frozenset({
    "EMPTY_RESPONSE", "RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT",
})


@dataclass(frozen=True)
class RetryPolicy:
    kind: str = "normal"                 # normal | always | never
    max_attempts: int = 5
    retryable: Callable[[LlmFailure], bool] = lambda f: f.code in RETRYABLE_CODES
    base_delay_ms: int = 500
    max_delay_ms: int = 10_000


DEFAULT_RETRY = RetryPolicy()


def is_retryable(failure: LlmFailure) -> bool:
    """按默认重试策略判断该 failure 是否可重试。"""
    return DEFAULT_RETRY.retryable(failure)


# ---------------------------------------------------------------------------
# 模型能力表（本实现只写死几个常见模型）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelCapability:
    context_window: int = 128_000
    default_max_tokens: int = 4096
    system_prompt_update: str = "replace"   # replace | in-history
    tool_update: str = "replace"


MODEL_CAPABILITIES: dict[str, ModelCapability] = {
    "deepseek-chat": ModelCapability(context_window=128_000, default_max_tokens=4096),
    "deepseek-reasoner": ModelCapability(context_window=128_000, default_max_tokens=8192),
}


@dataclass(frozen=True)
class ModelInfo:
    id: str
    context_window: int = 128_000


# ---------------------------------------------------------------------------
# 请求/scalar 参数对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LlmCallConfig:
    """一次调用的路由与参数（对应 dsh: LlmCallConfig）。"""

    provider: str = "deepseek"
    model: str = "deepseek-chat"
    max_tokens: int | None = None
    temperature: float | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class StreamOptions:
    """传给 adapter.stream() 的参数。"""

    model: str = "deepseek-chat"
    messages: tuple[Any, ...] = ()
    tools: tuple[Any, ...] = ()
    max_tokens: int | None = None
    temperature: float | None = None
    config: LlmCallConfig | None = None
    signal: Any = None
