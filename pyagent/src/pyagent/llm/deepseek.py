"""DeepSeek 适配器。

对应 dsh: packages/llm/llm-deepseek/src/。

**偏离 dsh**：dsh 默认走 Anthropic Messages 兼容端点（/anthropic/messages）；
本实现走 OpenAI Chat Completions 兼容端点（https://api.deepseek.com/chat/completions），
因为文档更普及、便于对照学习。若需对齐，另写一个 AnthropicAdapter 即可 ——
不改任何上层代码（这正是 seam 的价值）。
"""

from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import httpx

from .adapter import LlmAdapter
from .types import (
    AssistantMessage,
    ContentBlock,
    Finish,
    LlmCallConfig,
    Message,
    ModelCapability,
    ModelInfo,
    ReasoningBlock,
    ReasoningDelta,
    StreamOptions,
    SystemMessage,
    TextBlock,
    TextDelta,
    TokenUsage,
    ToolCallBlock,
    ToolCallDelta,
    ToolResultMessage,
    UsageChunk,
    UserMessage,
)

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"

# .env 文件位置：pyagent/.env（相对本文件：src/pyagent/llm/deepseek.py → 上溯 3 层到 pyagent/）
_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".env")


def _load_dotenv() -> dict[str, str]:
    """读取 pyagent/.env（迷你加载器，不引第三方依赖）。

    格式：每行 ``KEY=VALUE``；忽略空行与 ``#`` 注释；去掉首尾空白与成对引号。
    文件不存在或读取失败 → 返回空 dict（不抛错）。
    """
    values: dict[str, str] = {}
    try:
        with open(_ENV_FILE, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key:
                    values[key] = value
    except OSError:
        return {}
    return values


def _env_or_dotenv(name: str, dotenv: dict[str, str] | None = None) -> str:
    """取配置值：真实环境变量优先，其次 .env 文件。"""
    value = os.environ.get(name)
    if value:
        return value
    if dotenv is None:
        dotenv = _load_dotenv()
    return dotenv.get(name, "")


class DeepSeekAdapter(LlmAdapter):
    """DeepSeek 适配器（OpenAI 兼容 Chat Completions）。"""

    providers = ("deepseek",)

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 60.0,
        transport: Any = None,
    ) -> None:
        """构造 DeepSeek 适配器：api_key 优先级 显式参数 → 环境变量 → .env → 空。"""
        dotenv = _load_dotenv()
        # 优先级：显式参数 → 环境变量 → pyagent/.env → 默认值
        self._api_key = api_key or _env_or_dotenv("DEEPSEEK_API_KEY", dotenv)
        self._base_url = (
            base_url or _env_or_dotenv("DEEPSEEK_BASE_URL", dotenv) or DEFAULT_BASE_URL
        ).rstrip("/")
        self._timeout = timeout
        self._transport = transport  # 测试可注入 httpx.MockTransport

    # ------------------------------------------------------------------ 可选覆盖

    def list_models(self) -> list[ModelInfo]:
        """返回内置模型目录（deepseek-chat / deepseek-reasoner）。"""
        return [
            ModelInfo("deepseek-chat", 128_000),
            ModelInfo("deepseek-reasoner", 128_000),
        ]

    def resolve_model(self, model: str) -> ModelCapability | None:
        """解析模型能力（上下文窗口 / 默认 max_tokens）。"""
        if model == "deepseek-chat":
            return ModelCapability(context_window=128_000, default_max_tokens=4096)
        if model == "deepseek-reasoner":
            return ModelCapability(context_window=128_000, default_max_tokens=8192)
        return None

    # ------------------------------------------------------------------ 流式

    async def stream(self, options: StreamOptions) -> AsyncIterator[Any]:
        """流式调用 /chat/completions：解析 SSE 并产出 StreamChunk。"""
        payload: dict[str, Any] = {
            "model": options.model or DEFAULT_MODEL,
            "messages": to_openai_messages(options.messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if options.tools:
            payload["tools"] = to_openai_tools(options.tools)
        if options.max_tokens is not None:
            payload["max_tokens"] = options.max_tokens
        if options.temperature is not None:
            payload["temperature"] = options.temperature

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        client = httpx.AsyncClient(
            base_url=self._base_url, timeout=self._timeout, transport=self._transport,
        )
        try:
            async with client.stream("POST", "/chat/completions",
                                     headers=headers, json=payload) as res:
                res.raise_for_status()
                tool_index: dict[str, int] = {}
                async for event in sse_lines(res):
                    if event == "[DONE]":
                        break
                    chunk = json.loads(event)
                    for c in _parse_chunk(chunk, tool_index):
                        yield c
        finally:
            await client.aclose()

        yield Finish(reason="stop")

    def _base_url_used(self) -> str:  # pragma: no cover - diagnostics
        """诊断用：返回当前 base URL。"""
        return self._base_url


# ---------------------------------------------------------------------------
# SSE 行解析
# ---------------------------------------------------------------------------


async def sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    """从 httpx 流式响应中解析 SSE 的 ``data:`` 负载行。"""
    async for raw in response.aiter_lines():
        if not raw:
            continue
        if raw.startswith("data:"):
            data = raw[5:].strip()
            if data:
                yield data


# ---------------------------------------------------------------------------
# chunk 解析（归一为 StreamChunk）
# ---------------------------------------------------------------------------


# 块 index 分配（避免 reasoning 与 text 撞在同一个 index 上）：
#   reasoning → 0；text → 1；tool-call i → 2 + i
_IDX_REASONING = 0
_IDX_TEXT = 1
_IDX_TOOL_BASE = 2


def _parse_chunk(chunk: dict[str, Any],
                 tool_index: dict[str, int] | None = None) -> list[Any]:
    """把一个 OpenAI 兼容 stream chunk 转为 StreamChunk 列表。

    ``tool_index``：可选 dict（tc.id → index），用于把同一 tool call 的多个
    增量 delta 归到同一个 index。

    块 index 约定：reasoning=0, text=1, tool-call i = 2+i。
    """
    out: list[Any] = []
    choices = chunk.get("choices") or []
    delta = (choices[0].get("delta") or {}) if choices else {}

    # 推理（reasoning_content）
    rc = delta.get("reasoning_content")
    if rc:
        out.append(ReasoningDelta(index=_IDX_REASONING, text=rc))
    # 正文
    content = delta.get("content")
    if content:
        out.append(TextDelta(index=_IDX_TEXT, text=content))
    # 工具调用：优先用 provider 给的 tc["index"]（OpenAI 流式规范：同一 tool call
    # 的多个 delta 共用同一个 index，且只有首个 delta 带 id/name）；没有 index 时
    # 回退到按 id 稳定映射。
    if delta.get("tool_calls"):
        if tool_index is None:
            tool_index = {}
        for tc in delta.get("tool_calls") or []:
            if "index" in tc and tc["index"] is not None:
                idx = int(tc["index"]) + _IDX_TOOL_BASE
                if tc.get("id"):
                    tool_index[tc["id"]] = idx
            else:
                tc_id = tc.get("id")
                if tc_id is None:
                    tc_id = f"anon-{len(tool_index)}"
                if tc_id not in tool_index:
                    tool_index[tc_id] = _IDX_TOOL_BASE + len(tool_index)
                idx = tool_index[tc_id]
            fn = tc.get("function") or {}
            out.append(ToolCallDelta(
                index=idx,
                id=tc.get("id") or "",
                name=fn.get("name"),
                arguments_delta=fn.get("arguments", ""),
            ))
    # usage（通常在最后一个 chunk）
    usage = chunk.get("usage")
    if usage:
        out.append(UsageChunk(usage=normalize_usage(usage)))
    return out


def normalize_usage(u: dict[str, Any]) -> TokenUsage:
    """把 DeepSeek/OpenAI usage 归一为互斥计数。

    **关键坑**：DeepSeek 的 ``prompt_tokens`` **把缓存命中折进总数**，
    而统一 ``TokenUsage`` 要求各计数互斥 —— 必须减出来。
    """
    cache_read = u.get("prompt_cache_hit_tokens") or 0
    prompt_tokens = u.get("prompt_tokens", 0) or 0
    completion = u.get("completion_tokens", 0) or 0
    total = u.get("total_tokens")
    if total is None:
        total = prompt_tokens + completion
    return TokenUsage(
        input_tokens=prompt_tokens - cache_read,
        cache_read_tokens=cache_read,
        cache_write_tokens=0,
        output_tokens=completion,
        total_tokens=total,
    )


# ---------------------------------------------------------------------------
# 消息 → OpenAI 格式
# ---------------------------------------------------------------------------


def to_openai_messages(messages: tuple[Any, ...]) -> list[dict[str, Any]]:
    """把内部 Message 转成 OpenAI Chat Completions 的 messages 数组。

    - assistant 带 tool-call 块 → OpenAI 的 ``tool_calls`` 形态
      （``{"role":"assistant","content":…,"tool_calls":[{"id","type":"function","function":{"name","arguments"}}]}``）
    - tool 消息 → ``{"role":"tool","tool_call_id":…,"content":…}``
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        role = getattr(m, "role", None)
        blocks = getattr(m, "content", ()) or ()
        if role == "user":
            out.append({"role": "user", "content": _blocks_to_openai(blocks)})
        elif role == "system":
            out.append({"role": "system", "content": _blocks_to_openai(blocks)})
        elif role == "assistant":
            tool_calls = [b for b in blocks if getattr(b, "type", None) == "tool-call"]
            text = _blocks_to_openai(blocks)
            if tool_calls:
                out.append({
                    "role": "assistant",
                    "content": text or None,
                    "tool_calls": [
                        {"id": getattr(b, "id", ""),
                         "type": "function",
                         "function": {"name": getattr(b, "name", ""),
                                      "arguments": getattr(b, "arguments", "") or "{}"}}
                        for b in tool_calls
                    ],
                })
            else:
                out.append({"role": "assistant", "content": text})
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": getattr(m, "tool_call_id", ""),
                "content": _blocks_to_openai(blocks),
            })
    return out


def _block_type(b: Any) -> Any:
    """取块的 type 字段（兼容 dict 与 dataclass）。"""
    return b.get("type") if isinstance(b, dict) else getattr(b, "type", None)


def _block_field(b: Any, name: str, default: Any = "") -> Any:
    """取块的字段值（兼容 dict 与 dataclass）。"""
    if isinstance(b, dict):
        return b.get(name, default)
    return getattr(b, name, default)


def _blocks_to_openai(blocks: tuple[Any, ...]) -> Any:
    """把 ContentBlock 列表转为 OpenAI content。

    - 纯文本块 → 字符串（简化）
    - 含图片 → OpenAI 多段数组
    - 兼容 dict 形态（tool/result 的 content 是 dict 列表）
    """
    if not blocks:
        return ""
    has_image = any(_block_type(b) == "image" for b in blocks)
    if has_image:
        parts: list[dict[str, Any]] = []
        for b in blocks:
            t = _block_type(b)
            if t == "text":
                parts.append({"type": "text", "text": _block_field(b, "text")})
            elif t == "image":
                parts.append({"type": "image_url", "image_url": {
                    "url": f"data:{_block_field(b, 'media_type', 'image/png')};base64,{_block_field(b, 'data')}"
                }})
            elif t == "reasoning":
                pass  # reasoning 不回传
        return parts
    # 纯文本：拼接所有 text block
    texts = [_block_field(b, "text") for b in blocks if _block_type(b) == "text"]
    return "\n".join(texts)


def to_openai_tools(tools: tuple[Any, ...]) -> list[dict[str, Any]]:
    """把工具 schema 转成 OpenAI tools 数组。

    接受两种输入：
    - 已是 OpenAI function 形态的 dict（``{"type":"function","function":{...}}``）→ 原样
    - 工具 schema dict / 对象（``{"name","description","parameters"}``）→ 包装为 function
    """
    out: list[dict[str, Any]] = []
    for t in tools:
        if isinstance(t, dict):
            if t.get("type") == "function" and "function" in t:
                out.append(t)                       # 已是 OpenAI 形态
            else:
                out.append({"type": "function", "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters", {"type": "object"}),
                }})
        else:
            out.append({"type": "function", "function": {
                "name": getattr(t, "name", ""),
                "description": getattr(t, "description", ""),
                "parameters": getattr(t, "parameters", {"type": "object"}),
            }})
    return out


# ---------------------------------------------------------------------------
# assistant 消息构造（供 agent-loop 用）
# ---------------------------------------------------------------------------


def assistant_from_blocks(blocks: list[ContentBlock]) -> AssistantMessage:
    """把组装好的 blocks 包成 AssistantMessage。"""
    return AssistantMessage(content=tuple(blocks))
