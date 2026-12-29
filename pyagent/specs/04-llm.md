# 模块 04：LLM 适配（llm）

- 目录：`pyagent/llm/`
- 服务：`ctx.llm`
- dsh 对应：`packages/llm/llm/`、`packages/llm/llm-deepseek/`、`packages/llm/llm-retry/`

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 对话词汇表（Message / ContentBlock） | 历史从哪来（session 管） |
| 流式 chunk 协议 | 何时发请求（agent 管） |
| 适配器注册与 `prepare_call()` | 工具怎么执行（tools 管） |
| 块组装（`BlockAssembler`） | 上下文压缩（本实现不做） |
| 错误归一化与重试策略定义 | 重试何时触发（agent 的 `request-error` 管） |

一句话：**定义"一次模型调用"的公共语言，让任何 provider 都能接进来。**

---

## 2. 核心概念：原始 chunk 协议

这是本模块最重要的设计。dsh 把"适配器要发什么"定义得**极窄**：

> 适配器只需发出格式正确的 `StreamChunk`，块组装不是它的职责。

```python
# 对应 dsh: packages/llm/llm/src/types.ts
from dataclasses import dataclass
from typing import Literal, Union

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
    block: "ContentBlock | None" = None

@dataclass(frozen=True)
class UsageChunk:
    type: Literal["usage"] = "usage"
    usage: "TokenUsage | None" = None

@dataclass(frozen=True)
class Finish:
    type: Literal["finish"] = "finish"
    reason: "FinishReason" = "stop"
    error: "LlmFailure | None" = None

StreamChunk = (BlockStart | TextDelta | ReasoningDelta | ToolCallDelta
               | BlockEnd | UsageChunk | Finish)
```

### 2.1 为什么这样设计

| 设计 | 意图 |
|---|---|
| `index` 关联交错 delta | 文本、推理、工具参数可以交错到达，靠 index 归位 |
| `block-end` 自带组装好的块 | 适配器能自己拼好就自己拼；不能的话 `BlockAssembler` 统一处理 |
| 工具参数是**原始 JSON 字符串** | 不在这里做 `json.loads`。流式过程中参数是不完整的，过早解析必失败 |
| `usage` 在 `finish` **之前** 发 | 保证"最后一条一定是 finish"这条不变量 |
| `finish` 之后**什么都不许发** | 消费者可以据此判定流已结束 |

### 2.2 消费方（BlockAssembler）

```python
# 对应 dsh: llm/src/assembler.ts
class BlockAssembler:
    def __init__(self) -> None:
        self._blocks: dict[int, dict] = {}
        self.finished: bool = False
        self.reason: str | None = None

    def accept(self, chunk: StreamChunk) -> None:
        match chunk.type:
            case "block-start":
                self._blocks[chunk.index] = {"type": chunk.block_type, "text": ""}
            case "text-delta":
                b = self._blocks.get(chunk.index)
                if b and b["type"] == "text":
                    b["text"] += chunk.text
            case "tool-call-delta":
                b = self._blocks.get(chunk.index)
                if b and b["type"] == "tool-call":
                    b["arguments"] = b.get("arguments", "") + chunk.arguments_delta
                    b["id"] = chunk.id or b.get("id")
                    b["name"] = chunk.name or b.get("name")
            case "block-end":
                if chunk.block is not None:
                    self._blocks[chunk.index] = chunk.block
            case "finish":
                self.finished = True
                self.reason = chunk.reason

    def finish(self) -> tuple[list[ContentBlock], str]:
        blocks = [complete(v) for _, v in sorted(self._blocks.items())]
        assert self.reason is not None
        return blocks, self.reason
```

---

## 3. 数据结构

### 3.1 ContentBlock：判别联合

```python
# 对应 dsh: ContentBlockMap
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
    id: "ToolCallId" = ""   # 新 str 子类
    name: str = ""
    arguments: str = ""     # 原始 JSON 字符串，不解析

ContentBlock = TextBlock | ReasoningBlock | ImageBlock | ToolCallBlock
```

**为什么内容是 frozen**：消息一旦进入历史就不该被改。Python 的 `@dataclass(frozen=True)` 在属性赋值时抛 `FrozenInstanceError`，效果接近 dsh 的 `Object.freeze`。

### 3.2 Message

```python
@dataclass(frozen=True)
class UserMessage:
    role: Literal["user"] = "user"
    content: tuple[ContentBlock, ...] = ()
    # 区分：真人输入 / 注入上下文 / 目标续跑
    source: Literal["human", "injected", "goal"] = "human"

@dataclass(frozen=True)
class SystemMessage:
    role: Literal["system"] = "system"
    content: tuple[ContentBlock, ...] = ()

@dataclass(frozen=True)
class AssistantMessage:
    role: Literal["assistant"] = "assistant"
    content: tuple[ContentBlock, ...] = ()
    interrupted: bool | None = None

@dataclass(frozen=True)
class ToolResultMessage:
    role: Literal["tool"] = "tool"
    tool_call_id: "ToolCallId" = ""
    content: tuple[ContentBlock, ...] = ()
    is_error: bool | None = None

Message = UserMessage | SystemMessage | AssistantMessage | ToolResultMessage
```

**`source` 字段的价值**：三种 user 消息在界面上的呈现完全不同，但模型看到的都是 user 角色。区分写在数据里，而不是靠字符串推断。

### 3.3 TokenUsage：计数互斥

```python
@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    cache_read_tokens: int = 0      # 其中命中缓存的部分（input_tokens 的子集，不要重复相加）
    cache_write_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
```

**关键坑**：DeepSeek 的 `prompt_tokens` **把缓存命中折进总数**，而统一 `TokenUsage` 要求各计数互斥。所以适配器必须减出来：

```python
input_tokens = usage["prompt_tokens"] - (usage.get("prompt_cache_hit_tokens") or 0)
```

如果不减，压缩阈值的计算会系统性偏低，导致该压缩时没压缩。

---

## 4. LlmAdapter：只需实现 stream()

```python
# 对应 dsh: llm/src/index.ts LlmAdapter
from abc import ABC, abstractmethod
from typing import AsyncIterator, ClassVar

class LlmAdapter(ABC):
    providers: ClassVar[tuple[str, ...]] = ()

    # 唯一的必需方法
    @abstractmethod
    def stream(self, options: "StreamOptions") -> AsyncIterator[StreamChunk]: ...

    # 可选
    def list_models(self) -> list["ModelInfo"]: return []
    def resolve_model(self, model: str) -> "ModelCapability | None": return None
    def prepare_call(self, config: "LlmCallConfig",
                     signal: "CancelToken") -> "PreparedLlmCall": ...
    def retry_policy(self) -> "RetryPolicy": return DEFAULT_RETRY
```

### 4.1 `prepare_call` 的两条硬约束

dsh：`PreparedLlmCall.stream()` 只能调用一次，且 `options` 的 config 必须等于 `config`。

```python
@dataclass
class PreparedLlmCall:
    config: LlmCallConfig
    context_window: int
    adapter_defaults: dict[str, bool]        # 如 {"max_tokens": True}
    _dispatched: bool = False

    def stream(self, options: "StreamOptions") -> AsyncIterator[StreamChunk]:
        if self._dispatched:
            raise SnapshotError("INVALID_PREPARED_CALL",
                                "prepared call may only be dispatched once")
        self._dispatched = True
        if options.config != self.config:
            raise SnapshotError("INVALID_PREPARED_CALL",
                                "stream options config must equal the prepared config")
        return self._impl.stream(options)
```

**为什么只能调一次**：防止"物化的默认值"与"实际发送的请求"漂移。也防止 HMR 或设置切换把**一代**能力（如 128k 窗口）嫁接到**另一代**端点上（如 64k 端点）。

**`adapter_defaults` 的作用**：记录哪些字段是适配器补的（如 `max_tokens`）。下一步循环会把它们剥掉重新物化，否则用户改设置后新默认值不会生效。

---

## 5. 注册与路由

```python
class LlmService(Service):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx, "llm")
        self._adapters: dict[str, LlmAdapter] = {}

    def register_adapter(self, providers: tuple[str, ...],
                         adapter: LlmAdapter) -> Disposable:
        for p in providers:
            if p in self._adapters:
                raise ValueError(f"duplicate route: {p}")
        def execute():
            for p in providers:
                self._adapters[p] = adapter
            def dispose():
                for p in providers:
                    self._adapters.pop(p, None)
            return dispose
        return self.ctx.effect(execute, f"llm.register_adapter({','.join(providers)})")

    def prepare_call(self, config: LlmCallConfig,
                     signal: CancelToken) -> PreparedLlmCall:
        adapter = self._adapters.get(config.provider) or self._adapters.get("*")
        if adapter is None:
            raise LlmError(LlmFailure(code="NO_ADAPTER"))
        return adapter.prepare_call(config, signal)
```

**"路由"是 `provider + model` 的组合键**，而非仅 provider。

---

## 6. DeepSeek 适配器

本实现只做 DeepSeek 一个，但**结构完全按"可替换"来写**，以便展示 seam。

### 6.1 端点与协议

dsh 的默认端点是 **Anthropic Messages 兼容**。本实现为降低学习门槛，**选择 OpenAI 兼容端点**（`https://api.deepseek.com/chat/completions`），因为它更常见、文档更多。**这是本实现相对 dsh 的偏离，必须在注释里标注。**

```python
# 偏离 dsh：dsh 默认走 Anthropic Messages 兼容端点(/anthropic/messages)；
# 本实现走 OpenAI Chat Completions 兼容端点，因为文档更普及、便于对照学习。
# 若需对齐，只需另写一个 AnthropicAdapter，不改任何上层代码 —— 这正是 seam 的价值。
```

### 6.2 流式解析

```python
class DeepSeekAdapter(LlmAdapter):
    providers = ("deepseek",)

    async def stream(self, options: StreamOptions) -> AsyncIterator[StreamChunk]:
        async with self._http.stream(
            "POST", "/chat/completions",
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={
                "model": options.model,
                "messages": to_openai_messages(options.messages),
                "tools": to_openai_tools(options.tools),
                "stream": True,
            },
        ) as res:
            index = 0
            tool_index: dict[str, int] = {}
            async for line in sse_lines(res):
                if line == "[DONE]":
                    break
                chunk = json.loads(line)
                delta = (chunk.get("choices") or [{}])[0].get("delta") or {}

                if delta.get("reasoning_content"):
                    yield ReasoningDelta(index=0, text=delta["reasoning_content"])
                if delta.get("content"):
                    yield TextDelta(index=0, text=delta["content"])
                for tc in delta.get("tool_calls") or []:
                    n = tool_index.setdefault(tc["id"], index)
                    if n == index:
                        index += 1
                    yield ToolCallDelta(
                        index=n,
                        id=tc.get("id", ""),
                        name=(tc.get("function") or {}).get("name"),
                        arguments_delta=(tc.get("function") or {}).get("arguments", ""),
                    )
                if chunk.get("usage"):
                    yield UsageChunk(usage=normalize_usage(chunk["usage"]))
        yield Finish(reason="stop")
```

### 6.3 usage 归一化（关键坑）

```python
def normalize_usage(u: dict) -> TokenUsage:
    cache_read = u.get("prompt_cache_hit_tokens") or 0
    return TokenUsage(
        # 必须减出缓存命中，否则计数会重复
        input_tokens=u["prompt_tokens"] - cache_read,
        cache_read_tokens=cache_read,
        cache_write_tokens=0,
        output_tokens=u.get("completion_tokens", 0),
        total_tokens=u.get("total_tokens", u.get("prompt_tokens", 0) + u.get("completion_tokens", 0)),
    )
```

---

## 7. 错误归一化

```python
# 对应 dsh: LlmFailure
from dataclasses import dataclass

@dataclass(frozen=True)
class LlmFailure:
    code: Literal[
        "RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT",
        "EMPTY_RESPONSE", "CONTEXT_WINDOW_EXCEEDED", "INVALID_REQUEST",
        "NO_ADAPTER", "ABORTED", "UNKNOWN",
    ]
    status: int | None = None
    error_chain: str | None = None

class LlmError(Exception):
    def __init__(self, failure: LlmFailure) -> None:
        super().__init__(failure.code)
        self.failure = failure
```

**"失败一律结构化"** 的价值：`turn/end.reason.error` 永远是 `LlmFailure`，插件不必解析自由文本。这直接支持了"重试策略决定是否重试"。

---

## 8. 重试策略：定义在 llm，执行在 agent

```python
# 对应 dsh: llm/src/retry-policy.ts
@dataclass(frozen=True)
class RetryPolicy:
    kind: Literal["normal", "always", "never"] = "normal"
    max_attempts: int = 5
    retryable: Callable[[LlmFailure], bool] = lambda f: f.code in RETRYABLE_CODES
    base_delay_ms: int = 500
    max_delay_ms: int = 10_000

DEFAULT_RETRY = RetryPolicy()

RETRYABLE_CODES = frozenset({
    "EMPTY_RESPONSE", "RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT",
})
```

**分工**：`llm` 只**定义**策略；`agent` 监听 `agent/request-error` 并**执行**重试。这样重试不影响适配器，适配器也不知道自己会被重试几次。

```python
# 对应 dsh: 重试不重跑 pre-step 与 users
async def on_request_error(payload, next):
    failure, signal = payload.failure, payload.signal
    if not is_retryable(failure):
        return await next()
    attempt = attempts.get(agent, 0)
    if attempt >= policy.max_attempts:
        return await next()
    attempts[agent] = attempt + 1
    await asyncio.sleep(backoff(attempt))
    return RetryAction(kind="retry")     # agent 收到后只重新 prepare，不重复 pre-step
```

---

## 9. `llm/stream` waterfall

```python
# 对应 dsh: adapter 查找发生在 waterfall 的终末 continuation
async def stream_with_waterfall(self, options: StreamOptions) -> AsyncIterator[StreamChunk]:
    async def final() -> AsyncIterator[StreamChunk]:
        # 终末 continuation：此时才真正查找 adapter
        adapter = self._find_adapter(options)
        return self._adapter_stream(adapter, options)
    return await self._ctx.events.waterfall("llm/stream", options, final)
```

**为什么在终末才查 adapter**：监听者可以**短路**（直接返回假数据，用于测试）或**改路由**（把 `deepseek/xxx` 改成 `mock/xxx`）。若提前查好，这两种能力都没有了。

### 9.1 错误折叠为终末 chunk

```python
async def _adapter_stream(self, adapter, options):
    try:
        async for chunk in adapter.stream(options):
            yield chunk
    except Exception as error:
        # 把"选 adapter/派发/迭代失败"统一折叠为一个终末错误 chunk，
        # 消费者不会看到抛出的异常
        yield Finish(reason="error", error=normalize_error(error))
```

**设计意图**：消费者永远用同一种方式处理结束（读 `finish`），不用写 `try/except`。注意边界：**中间件与下游消费者的失败仍然照常抛**，只有 adapter 自身的失败被折叠。

---

## 10. 时序

```mermaid
sequenceDiagram
  participant Agent
  participant Llm as LlmService
  participant Mw as waterfall 监听者
  participant Adp as DeepSeekAdapter
  participant Asm as BlockAssembler

  Agent->>Llm: prepare_call(config, signal)
  Llm->>Adp: resolve_model(config)
  Adp-->>Llm: context_window, adapter_defaults
  Llm-->>Agent: PreparedLlmCall

  Agent->>Llm: stream(options)
  Llm->>Mw: waterfall 派发
  Mw->>Mw: 可短路或改路由
  Mw->>Llm: 终末 continuation
  Llm->>Adp: stream(options)
  loop SSE
    Adp-->>Llm: StreamChunk
    Llm-->>Agent: StreamChunk
    Agent->>Asm: accept(chunk)
  end
  Adp-->>Llm: finish
  Llm-->>Agent: finish
  Agent->>Asm: finish()
  Asm-->>Agent: (blocks, reason)
```

---

## 11. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| Anthropic Messages 兼容端点 | **OpenAI Chat Completions 兼容端点**（更普及，便于学习） |
| reasoning 签名重放（`thinking.signature`） | 不做 |
| 多模态（图片走附件服务投影） | 图片直接 base64 内联 |
| `listModels` / 模型目录 | 只写死几个常见模型的能力表 |
| pi-ai 等多 provider 适配 | 只做 DeepSeek 一个 |
| `forAdapter` 剥离 replayState | 不做（没有 replay 概念） |
| 工具增删的 `tool-addition/removal` 块 | 不做（工具集在一次会话内固定） |

---

## 12. 验收标准

1. **流式解析**：对真实 DeepSeek API 发一次请求，能按顺序收到 text-delta，最终收到 finish。
2. **块组装**：交错的 text + tool-call delta 能被 `BlockAssembler` 正确归位。
3. **工具参数不解析**：`tool-call-delta` 累积后是完整 JSON 字符串，由 tools 层负责解析。
4. **usage 减缓存**：构造 `prompt_tokens=100, cache_read=80`，断言 `input_tokens == 20`。
5. **注册原子性**：注册 `('a','b')` 后 `a` 已存在 → 抛错且 `b` **未被注册**。
6. **prepare_call 一次**：调用两次 `stream()` → 第二次抛 `INVALID_PREPARED_CALL`。
7. **waterfall 短路**：注册一个监听者直接返回假流 → 真实 adapter 不会被调用。
8. **错误折叠**：adapter 抛错 → 消费者收到 `finish: error` 而非异常。
9. **`llm/stream` 改路由**：监听者把 provider 改成 `mock` → 走 mock 适配器。

**第 4 条是最实际的一条** —— 它是"看似对、实则系统性偏差"的典型陷阱。

---

## 13. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `StreamChunk` | `packages/llm/llm/src/types.ts` |
| `ContentBlockMap` | `packages/llm/llm/src/types.ts` |
| `LlmAdapter` 基类 | `packages/llm/llm/src/index.ts` |
| `prepare_call` | `packages/llm/llm/src/index.ts` |
| 重试策略 | `packages/llm/llm/src/retry-policy.ts` |
| DeepSeek 适配器 | `packages/llm/llm-deepseek/src/` |
| 块组装 | `packages/llm/llm/src/assembler.ts` |
| 重试执行插件 | `packages/llm/llm-retry/` |
