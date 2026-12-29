# 模块 04：LLM 适配（llm）

- 目录：`src/llm/`
- 服务：`ctx.llm`
- dsh 对应：`packages/llm/llm/`、`packages/llm/llm-deepseek/`、`packages/llm/llm-retry/`

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 对话词汇表（Message / ContentBlock） | 历史从哪来（session 管） |
| 流式 chunk 协议 | 何时发请求（agent 管） |
| 适配器注册与 `prepareCall()` | 工具怎么执行（tools 管） |
| 块组装（`BlockAssembler`） | 上下文压缩（本实现不做） |
| 错误归一化与重试策略定义 | 重试何时触发（agent 的 `request-error` 管） |

一句话：**定义"一次模型调用"的公共语言，让任何 provider 都能接进来。**

---

## 2. 核心概念：原始 chunk 协议

这是本模块最重要的设计。dsh 把"适配器要发什么"定义得**极窄**：

> 适配器只需发出格式正确的 `StreamChunk`，块组装不是它的职责。

```ts
// 对应 dsh: packages/llm/llm/src/types.ts
export type StreamChunk =
  | { type: 'block-start'; index: number; blockType: ContentBlockType }
  | { type: 'text-delta'; index: number; text: string }
  | { type: 'reasoning-delta'; index: number; text: string }
  | { type: 'tool-call-delta'; index: number; id: ToolCallId; name?: string; argumentsDelta: string }
  | { type: 'block-end'; index: number; block: ContentBlock }
  | { type: 'usage'; usage: TokenUsage }
  | { type: 'finish'; reason: FinishReason }
```

### 2.1 为什么这样设计

| 设计 | 意图 |
|---|---|
| `index` 关联交错 delta | 文本、推理、工具参数可以交错到达，靠 index 归位 |
| `block-end` 自带组装好的块 | 适配器能自己拼好就自己拼；不能的话 `BlockAssembler` 统一处理 |
| 工具参数是**原始 JSON 字符串** | 不在这里做 `JSON.parse`。因为流式过程中参数是不完整的，过早解析必失败 |
| `usage` 在 `finish` **之前** 发 | 保证"最后一条一定是 finish"这条不变量 |
| `finish` 之后**什么都不许发** | 消费者可以据此判定流已结束 |

### 2.2 消费方（BlockAssembler）

```ts
// 对应 dsh: llm/src/assembler.ts
export class BlockAssembler {
  private readonly blocks = new Map<number, PartialBlock>()

  accept(chunk: StreamChunk): void {
    switch (chunk.type) {
      case 'block-start':
        this.blocks.set(chunk.index, { type: chunk.blockType, text: '' })
        break
      case 'text-delta': {
        const b = this.blocks.get(chunk.index)
        if (b?.type === 'text') b.text += chunk.text
        break
      }
      case 'tool-call-delta': {
        const b = this.blocks.get(chunk.index)
        if (b?.type === 'tool-call') b.arguments += chunk.argumentsDelta
        break
      }
      case 'block-end':
        // 适配器已给完整块，直接采纳
        this.blocks.set(chunk.index, chunk.block)
        break
      case 'finish':
        this.finished = true
        this.reason = chunk.reason
        break
    }
  }

  finish(): { blocks: ContentBlock[]; reason: FinishReason } {
    // 按 index 排序输出
    const blocks = [...this.blocks.entries()]
      .sort(([a], [b]) => a - b)
      .map(([, b]) => complete(b))
    return { blocks, reason: this.reason! }
  }
}
```

---

## 3. 数据结构

### 3.1 ContentBlock：合并扩展

```ts
// 对应 dsh: ContentBlockMap
export interface ContentBlockMap {
  text: TextBlock
  reasoning: ReasoningBlock
  image: ImageBlock
  'tool-call': ToolCallBlock
}

export type ContentBlockType = keyof ContentBlockMap
export type ContentBlock = ContentBlockMap[ContentBlockType]

export interface TextBlock { readonly type: 'text'; readonly text: string }
export interface ReasoningBlock { readonly type: 'reasoning'; readonly text: string }

export interface ImageBlock {
  readonly type: 'image'
  /** 媒体类型，如 image/png */
  readonly mediaType: string
  /** base64；本实现不走附件服务，直接内联 */
  readonly data: string
}

export interface ToolCallBlock {
  readonly type: 'tool-call'
  readonly id: ToolCallId
  readonly name: string
  /** 原始 JSON 字符串，不解析 */
  readonly arguments: string
}
```

**为什么内容是 `readonly`**：消息一旦进入历史就不该被改。dsh 用 `deep-frozen` 实现，本实现用 `readonly` + `Object.freeze`。

### 3.2 Message

```ts
export type Message =
  | UserMessage
  | SystemMessage
  | DeveloperMessage
  | AssistantMessage
  | ToolResultMessage

export interface UserMessage {
  readonly role: 'user'
  readonly content: readonly ContentBlock[]
  /** 区分：真人输入 / 注入上下文 / 目标续跑 */
  readonly source: 'human' | 'injected' | 'goal'
}

export interface SystemMessage {
  readonly role: 'system'
  readonly content: readonly ContentBlock[]
}

export interface AssistantMessage {
  readonly role: 'assistant'
  readonly content: readonly ContentBlock[]
  /** 因取消而中断，且中断前已交付部分文本 */
  readonly interrupted?: true
}

export interface ToolResultMessage {
  readonly role: 'tool'
  readonly toolCallId: ToolCallId
  readonly content: readonly ContentBlock[]
  readonly isError?: boolean
}
```

**`source` 字段的价值**：三种 user 消息在界面上的呈现完全不同，但模型看到的都是 user 角色。区分写在数据里，而不是靠字符串推断。

### 3.3 TokenUsage：计数互斥

```ts
export interface TokenUsage {
  readonly inputTokens: number
  /** 其中命中缓存的部分（inputTokens 的子集，不要重复相加） */
  readonly cacheReadTokens: number
  readonly cacheWriteTokens: number
  readonly outputTokens: number
  readonly totalTokens: number
}
```

**关键坑**：DeepSeek 的 `prompt_tokens` **把缓存命中折进总数**，而统一 `TokenUsage` 要求各计数互斥。所以适配器必须减出来：

```ts
inputTokens: usage.prompt_tokens - (usage.cache_read_input_tokens ?? 0)
```

如果不减，压缩阈值的计算会系统性偏低，导致该压缩时没压缩。

---

## 4. LlmAdapter：只需实现 stream()

```ts
// 对应 dsh: llm/src/index.ts LlmAdapter
export abstract class LlmAdapter {
  /** 该适配器负责的路由，如 'deepseek' */
  abstract readonly providers: readonly string[]

  /** 唯一的必需方法 */
  abstract stream(options: StreamOptions): AsyncIterable<StreamChunk>

  /** 可选：模型目录（只是建议，不是路由白名单） */
  listModels?(): readonly ModelInfo[]

  /** 可选：解析模型能力 */
  resolveModel?(model: string): ModelCapability | undefined

  /** 可选：准备调用，可绑定一代能力 */
  prepareCall?(config: LlmCallConfig, signal: AbortSignal): PreparedLlmCall

  /** 可选：该 provider 的重试策略 */
  retryPolicy?(): RetryPolicy
}
```

### 4.1 `prepareCall` 的两条硬约束

dsh：`PreparedLlmCall.stream()` 只能调用一次，且 `options` 的 config 必须等于 `config`。

```ts
export interface PreparedLlmCall {
  readonly config: LlmCallConfig
  readonly contextWindow: number
  readonly adapterDefaults: Readonly<Record<string, true>>
  /** 只能调一次 */
  stream(options: StreamOptions): AsyncIterable<StreamChunk>
}
```

**为什么只能调一次**：防止"物化的默认值"与"实际发送的请求"漂移。也防止 HMR 或设置切换把**一代**能力（如 128k 窗口）嫁接到**另一代**端点上（如 64k 端点）。

**`adapterDefaults` 的作用**：记录哪些字段是适配器补的（如 `maxTokens`）。下一步循环会把它们剥掉重新物化，否则用户改设置后新默认值不会生效。

```ts
// 伪代码表达意图
config.agentDefaults = { maxTokens: true }   // 表示 maxTokens 是补的
// 下一次：剥掉 maxTokens，让新配置生效
```

---

## 5. 注册与路由

```ts
export class LlmService extends Service {
  private readonly adapters = new Map<string, LlmAdapter>()

  /** 原子注册多路由；任一重复则整批失败 */
  registerAdapter(providers: string[], adapter: LlmAdapter): AdapterRegistrationHandle {
    if (providers.some(p => this.adapters.has(p))) {
      throw new Error(`duplicate route: ${providers.find(p => this.adapters.has(p))}`)
    }
    return this.ctx.effect(() => {
      for (const p of providers) this.adapters.set(p, adapter)
      return () => { for (const p of providers) this.adapters.delete(p) }
    }, `llm.registerAdapter(${providers.join(',')})`)
  }

  /** 准备一次调用 */
  prepareCall(config: LlmCallConfig, signal: AbortSignal): Promise<PreparedLlmCall> {
    const adapter = this.adapters.get(config.provider)
      ?? this.adapters.get('*')                    // 通配
    if (!adapter) throw new LlmError({ code: 'NO_ADAPTER', provider: config.provider })
    // 含 async 原因：resolveModel 可能触发网络（如拉模型列表）
    return Promise.resolve(prepare(adapter, config, signal))
  }
}
```

**"路由"是 `provider + model` 的组合键**，而非仅 provider。

---

## 6. DeepSeek 适配器

本实现只做 DeepSeek 一个，但**结构完全按"可替换"来写**，以便展示 seam。

### 6.1 端点与协议

dsh 的默认端点是 **Anthropic Messages 兼容**：

- base URL：`https://api.deepseek.com/anthropic`
- 路径：`POST /messages`
- header：`anthropic-version: 2023-06-01`、`x-api-key`

本实现为降低学习门槛，**选择 OpenAI 兼容端点**（`https://api.deepseek.com/chat/completions`），因为它更常见、文档更多。**这是本实现相对 dsh 的偏离，必须在注释里标注。**

```ts
// 偏离 dsh：dsh 默认走 Anthropic Messages 兼容端点(/anthropic/messages)；
// 本实现走 OpenAI Chat Completions 兼容端点，因为文档更普及、便于对照学习。
// 若需对齐，只需另写一个 AnthropicAdapter，不改任何上层代码 —— 这正是 seam 的价值。
```

### 6.2 流式解析

```ts
export class DeepSeekAdapter extends LlmAdapter {
  readonly providers = ['deepseek'] as const

  async *stream(options: StreamOptions): AsyncIterable<StreamChunk> {
    const res = await this.http.post('/chat/completions', {
      json: { model: options.model, messages: options.messages, tools: options.tools, stream: true },
      headers: { authorization: `Bearer ${this.apiKey}` },
      signal: options.signal,
    })

    let index = 0
    const toolIndex = new Map<string, number>()

    for await (const line of sseLines(res)) {
      if (line === '[DONE]') break
      const chunk = JSON.parse(line)
      const delta = chunk.choices?.[0]?.delta
      if (!delta) continue

      if (delta.reasoning_content) {
        yield { type: 'reasoning-delta', index: 0, text: delta.reasoning_content }
      }
      if (delta.content) {
        yield { type: 'text-delta', index: 0, text: delta.content }
      }
      for (const tc of delta.tool_calls ?? []) {
        const n = toolIndex.get(tc.id) ?? index++
        toolIndex.set(tc.id, n)
        yield {
          type: 'tool-call-delta',
          index: n,
          id: tc.id as ToolCallId as any,
          name: tc.function?.name,
          argumentsDelta: tc.function?.arguments ?? '',
        }
      }
      if (chunk.usage) {
        yield { type: 'usage', usage: normalizeUsage(chunk.usage) }
      }
    }
    yield { type: 'finish', reason: 'stop' }
  }
}
```

### 6.3 usage 归一化（关键坑）

```ts
function normalizeUsage(u: DeepSeekUsage): TokenUsage {
  const cacheRead = u.prompt_cache_hit_tokens ?? 0
  return {
    // 必须减出缓存命中，否则计数会重复
    inputTokens: u.prompt_tokens - cacheRead,
    cacheReadTokens: cacheRead,
    cacheWriteTokens: 0,
    outputTokens: u.completion_tokens,
    totalTokens: u.total_tokens ?? u.prompt_tokens + u.completion_tokens,
  }
}
```

---

## 7. 错误归一化

```ts
// 对应 dsh: LlmFailure
export interface LlmFailure {
  readonly code:
    | 'RATE_LIMIT' | 'SERVER' | 'TIMEOUT' | 'TRANSPORT'
    | 'EMPTY_RESPONSE' | 'CONTEXT_WINDOW_EXCEEDED' | 'INVALID_REQUEST'
    | 'NO_ADAPTER' | 'ABORTED' | 'UNKNOWN'
  readonly status?: number
  /** 错误链文本，保留原始信息 */
  readonly errorChain?: string
}

export class LlmError extends Error {
  constructor(readonly failure: LlmFailure, options?: ErrorOptions) { super(failure.code, options) }
}
```

**"失败一律结构化"** 的价值：`turn/end.reason.error` 永远是 `LlmFailure`，插件不必解析自由文本。这直接支持了"重试策略决定是否重试"。

---

## 8. 重试策略：定义在 llm，执行在 agent

```ts
// 对应 dsh: llm/src/retry-policy.ts
export interface RetryPolicy {
  kind: 'normal' | 'always' | 'never'
  maxAttempts?: number
  retryable?: (f: LlmFailure) => boolean
  baseDelayMs?: number
  maxDelayMs?: number
}

export const DEFAULT_RETRY: RetryPolicy = {
  kind: 'normal',
  maxAttempts: 5,
  retryable: f => ['EMPTY_RESPONSE', 'RATE_LIMIT', 'SERVER', 'TIMEOUT', 'TRANSPORT'].includes(f.code),
  baseDelayMs: 500,     // 指数退避 + 10% 抖动
  maxDelayMs: 10_000,
}
```

**分工**：`llm` 只**定义**策略；`agent` 监听 `agent/request-error` 并**执行**重试。这样重试不影响适配器，适配器也不知道自己会被重试几次。

```ts
// 对应 dsh: 重试不重跑 pre-step 与 users
ctx.on('agent/request-error', async ({ failure, signal }, next) => {
  if (!isRetryable(failure)) return next()
  const attempt = attempts.get(agent) ?? 0
  if (attempt >= policy.maxAttempts!) return next()
  attempts.set(agent, attempt + 1)
  await sleep(backoff(attempt))
  return { kind: 'retry' }      // agent 收到后只重新 prepare，不重复 pre-step
})
```

---

## 9. `llm/stream` waterfall

```ts
// 对应 dsh: adapter 查找发生在 waterfall 的终末 continuation
async *streamWithWaterfall(options: StreamOptions): AsyncIterable<StreamChunk> {
  yield* await this.dispatch.waterfall('llm/stream', options, async () => {
    // 终末 continuation：此时才真正查找 adapter
    const adapter = this.findAdapter(options)
    return this.adapterStream(adapter, options)
  })
}
```

**为什么在终末才查 adapter**：监听者可以**短路**（直接 yield 假数据，用于测试）或**改路由**（把 `deepseek/xxx` 改成 `mock/xxx`）。若提前查好，这两种能力都没有了。

### 9.1 错误折叠为终末 chunk

```ts
private async *adapterStream(adapter, options): AsyncIterable<StreamChunk> {
  let emitted = false
  try {
    for await (const chunk of adapter.stream(options)) {
      emitted = true
      yield chunk
    }
  } catch (error) {
    // 把"选 adapter/派发/迭代失败"统一折叠为一个终末错误 chunk，
    // 消费者不会看到抛出的异常
    yield { type: 'finish', reason: 'error', error: normalize(error) }
  }
}
```

**设计意图**：消费者永远用同一种方式处理结束（读 `finish`），不用写 `try/catch`。注意注释里说的边界：**中间件与下游消费者的失败仍然照常抛**，只有 adapter 自身的失败被折叠。

---

## 10. 时序

```mermaid
sequenceDiagram
  participant Agent
  participant Llm as LlmService
  participant Mw as waterfall 监听者
  participant Adp as DeepSeekAdapter
  participant Asm as BlockAssembler

  Agent->>Llm: prepareCall(config, signal)
  Llm->>Adp: resolveModel(config)
  Adp-->>Llm: contextWindow, adapterDefaults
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
  Asm-->>Agent: {blocks, reason}
```

---

## 11. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| Anthropic Messages 兼容端点 | **OpenAI Chat Completions 兼容端点**（更普及，便于学习） |
| reasoning 签名重放（`thinking.signature`） | 不做（不缓存 reasoning 签名） |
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
4. **usage 减缓存**：构造 `prompt_tokens=100, cache_read=80`，断言 `inputTokens === 20`。
5. **注册原子性**：注册 `['a','b']` 后 `a` 已存在 → 抛错且 `b` **未被注册**。
6. **prepareCall 一次**：调用两次 `stream()` → 第二次抛 `INVALID_PREPARED_CALL`。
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
| `prepareCall` | `packages/llm/llm/src/index.ts` |
| 重试策略 | `packages/llm/llm/src/retry-policy.ts` |
| DeepSeek 适配器 | `packages/llm/llm-deepseek/src/` |
| 块组装 | `packages/llm/llm/src/assembler.ts` |
| 重试执行插件 | `packages/llm/llm-retry/` |
