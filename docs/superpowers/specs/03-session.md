# 模块 03：会话日志（session）

- 目录：`src/session/`
- 服务：`ctx.sessions`
- dsh 对应：`packages/core/session/`、`packages/session/session-persistence-jsonl/`
- **本模块是整个架构的真源**：模型看到的一切都从这里派生

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 只追加的事件日志与序号 | 事件内容怎么产生（agent/tools 管） |
| Surface 投影：日志 → 模型消息 | 消息怎么发给模型（llm 管） |
| `deriveMessages()` 增量推导 | 上下文压缩策略（compaction 管，本实现暂不做） |
| JSONL 持久化与崩溃恢复 | 事件的外部分发（server 消费 `session/event`） |

一句话：**永不修改的日志 + 从日志推导出的视图。**

---

## 2. 核心概念：模型可见 ⟺ 已记录

dsh 的硬规则。本实现用一个测试来守住它：

> 任何一次发给模型的请求，都能仅凭日志重建出完全相同的内容。

这条规则带来的连锁收益：

| 收益 | 原因 |
|---|---|
| 崩溃恢复 | 日志在，历史就在 |
| fork | 复制前 N 条事件即得一个新会话 |
| 重放调试 | 按日志重新跑一遍，结果一致 |
| UI 与模型同源 | 两者都从同一份事件投影 |

---

## 3. 数据结构

### 3.1 事件类型：Python/TS 的判别联合

dsh：`packages/core/session/src/types.ts:282`

```ts
// 对应 dsh: SessionEventMap
export interface SessionEventMap {
  'turn/start': { turn: number }
  'turn/end':   { turn: number; reason: TurnEndReason }
  'step/start': { turn: number; step: number }
  'step/end':   { turn: number; step: number }
  'user/message': UserMessage
  'system/message': { turn: number; step: number; message: SystemMessage }
  'assistant/message': {
    turn: number
    step: number
    message: AssistantMessage
    /** 内嵌产生它的紧凑流，保证可重放 */
    stream?: AssistantStreamRecord[]
  }
  'assistant/attempt': {
    turn: number; step: number
    stream: AssistantStreamRecord[]
  }
  'tool/call': {
    turn: number; step: number
    callId: ToolCallId; name: string
    /** 原始 JSON 字符串，不解析 */
    arguments: string
  }
  'tool/result': {
    turn: number; step: number
    callId: ToolCallId
    content: ContentBlock[]
    isError?: boolean
  }
}

/** 轮次结束原因：封闭联合 */
export type TurnEndReason =
  | { kind: 'completed' }
  | { kind: 'blocked' }
  | { kind: 'max-tokens' }
  | { kind: 'aborted'; reason: AbortCause }
  | { kind: 'error'; error: LlmFailure }
```

### 3.2 事件信封

```ts
// 对应 dsh: SessionEvent
export type SessionEvent = {
  [K in keyof SessionEventMap]: {
    type: K
    seq: SessionSeq
    time: number
    data: SessionEventMap[K]
    /** 不认识的类型能否被跳过；缺省 = 必须拒绝 */
    ignorable?: true
  } & (K extends SurfaceEventType ? SurfaceIntent : { surfaceOp?: never })
}[keyof SessionEventMap]

/** 只有这五种事件产生模型消息 */
export type SurfaceEventType =
  | 'system/message' | 'user/message' | 'assistant/message' | 'tool/result'

/** 表面意图：替换某个区间，或追加 */
export type SurfaceIntent =
  | { surfaceOp?: 'append' }
  | { surfaceOp: { op: 'replace'; startSeq: SessionSeq; endSeq: SessionSeq } }
```

**判别联合的价值**：`turn/start` 在**类型层面**就不可能带 `surfaceOp`。你无法"错把 turn/start 当成消息塞进历史"——编译器会拦住。这是 dsh 用类型系统做防御的典型手法。

### 3.3 Session 对象

```ts
export class Session {
  readonly id: SessionId
  readonly log: SessionEvent[] = []
  private _nextSeq: SessionSeq = 1
  readonly surface: SurfaceManager

  /** 追加一条事件；同步、不阻塞 */
  append<K extends keyof SessionEventMap>(
    type: K,
    data: SessionEventMap[K],
    intent?: SurfaceIntent,
  ): SessionEvent {
    const event = { type, seq: this._nextSeq++, time: Date.now(), data, ...intent }
    this.log.push(event)
    this.surface.accept(event)                    // 更新局部缓存
    this._persist?.enqueue(event)                 // 异步落盘
    this.ctx.emit('session/event', this, event)   // 通知订阅者
    return event
  }

  /** 从日志推导模型历史 */
  deriveMessages(): Message[] { return this.surface.deriveMessages(this.log) }
}
```

**注意 `append` 是同步的**。这是刻意的：事件顺序不能因 await 而乱。持久化走异步队列。

---

## 4. Surface：日志到消息的投影

### 4.1 SurfaceManager 的职责

维护一组"产生了消息的事件序号"，并支持 O(1) 尾部追加 + O(n) 重建。

```ts
// 对应 dsh: packages/core/session/src/surface.ts
export class SurfaceManager {
  /** 参与历史的事件序号，有序 */
  private nodes: SessionSeq[] = []
  /** 内容代数：每次 replace 或 message projection 递增 */
  private contentGeneration = 0
  /** 上次推导的位置，用于增量 */
  private derivedNodes = 0
  private derivedGeneration = 0
  private derived: Message[] = []

  accept(event: SessionEvent): void {
    if (!isSurfaceEvent(event)) return
    const op = event.surfaceOp
    if (!op || op === 'append') {
      this.nodes.push(event.seq)
    } else {
      // replace：把 [startSeq, endSeq] 移除，换成当前这条
      const from = this.nodes.indexOf(op.startSeq)
      const to = this.nodes.lastIndexOf(op.endSeq)
      if (from >= 0 && to >= from) {
        this.nodes.splice(from, to - from + 1, event.seq)
      } else {
        this.nodes.push(event.seq)
      }
      this.contentGeneration++
    }
  }
}
```

### 4.2 `deriveMessages()` 增量算法

dsh：`packages/core/session/src/surface.ts`

```ts
deriveMessages(log: SessionEvent[]): Message[] {
  if (this.contentGeneration !== this.derivedGeneration) {
    // 有 replace 或投影变更 → 整表重建
    this.derived = []
    this.derivedNodes = 0
    this.derivedGeneration = this.contentGeneration
  }
  for (let i = this.derivedNodes; i < this.nodes.length; i++) {
    const msg = deriveEventMessage(log, this.nodes[i]!)
    if (msg) this.derived.push(msg)     // 空内容（如只带 usage 的 assistant 消息）跳过
  }
  this.derivedNodes = this.nodes.length
  return [...this.derived]              // 新数组，元素是冻结对象
}
```

**三个性能要点**：
1. 纯尾部追加是 **O(新增)**，长会话每步几乎零成本。
2. 只有 `replace`（压缩）才整表重建。
3. 返回**新数组但复用冻结的 Message**，调用方改不动缓存。

### 4.3 空消息的边界

`assistant/message` 若只带 `usage` 而没有文本（max-tokens 触顶），派生结果是 `null`，**不进历史**。

这条规则容易被忽略：如果在历史里塞入一条空消息，某些模型 API 会直接 400。

---

## 5. 事件如何被扩展

```ts
// src/tools/types.ts —— 工具模块往会话事件表里加类型
declare module '../session/types.ts' {
  interface SessionEventMap {
    'tool/ptc-dispatch': { turn: number; step: number; callId: ToolCallId; script: string }
  }
}
```

对应 dsh 的 `declare module '@deepseek-ai/dsh-session/types'`。

**为什么不用字符串键的 Map**：因为声明合并能让 `append('tool/ptc-dispatch', data)` 得到完整类型检查——`data` 的字段名写错会编译失败。

---

## 6. `ignorable`：兼容性方向

```ts
/** 不认识的事件类型，读者能否跳过 */
ignorable?: true
```

规则：**不认识的类型若无此标记，读者必须拒绝重建会话。**

方向很关键：

| 默认值 | 忘标 marker 的后果 |
|---|---|
| 可忽略（错） | 静默续一个残缺会话 → 模型看到错误历史 |
| **不可忽略（对）** | 多拒绝一次，用户重开即可 |

**宁可过度拒绝，不可静默丢弃。**

本实现的处理：

```ts
export function assertReadable(event: unknown): asserts event is SessionEvent {
  if (!isKnownEventType(event.type) && !event.ignorable) {
    throw new SessionFormatError(
      `unknown event type "${event.type}" at seq ${event.seq}; ` +
      `it is not marked ignorable, so this session cannot be rebuilt safely`
    )
  }
}
```

---

## 7. 持久化：JSONL

### 7.1 文件布局

```
<root>/
└── <encoded-session-id>/
    ├── session.v1.jsonl        # 当前格式
    └── session.v1.jsonl.lock   # 单写者锁
```

**SessionId 必须转义**：它是外部传入的字符串，必须能安全成为路径段。

```ts
// 对应 dsh: encodeSegment()
export function encodeSegment(raw: string): string {
  // 拒绝空串、"."、".."、Windows 保留名；替换 / \ : * ? " < > | 与控制字符
  if (raw === '' || raw === '.' || raw === '..') throw new Error('invalid session id')
  return raw.replace(/[\/\\:*?"<>|\x00-\x1f]/g, c =>
    '%' + c.charCodeAt(0).toString(16).padStart(2, '0'))
}
```

**为什么必须转义**：`../` 会导致写到其它目录，`NUL` 会截断路径。这是最常见的安全漏洞来源之一。

### 7.2 写入策略

| 方面 | 做法 | 为什么 |
|---|---|---|
| 惰性创建 | `create()` 不写盘；首个 `append` 才写 | 避免空会话产生垃圾目录 |
| 单写者 | 文件锁 + 进程内单写者 | 两个进程同时写会交错损坏 |
| 每批 fsync | 一次 append 批次后 fsync | 崩溃时最多丢最后一批 |
| 失败回滚 | 写失败则 `truncate` 回先前长度 | 不让半个批次留下 |
| 不可变 | **已提交事件永不重写** | 重写即破坏了"日志是事实"的前提 |

```ts
export class JsonlPersistence {
  private handle: FileHandle | null = null
  private writeQueue: Promise<void> = Promise.resolve()

  enqueue(event: SessionEvent): void {
    // 串行化，不阻塞 append 调用方
    this.writeQueue = this.writeQueue.then(() => this.writeOne(event))
  }

  private async writeOne(event: SessionEvent): Promise<void> {
    if (!this.handle) await this.openAndClaim()
    const line = JSON.stringify(event) + '\n'
    const before = await this.handle.stat()
    try {
      await this.handle.write(line, before.size)
      await this.handle.sync()
    } catch (error) {
      await this.handle.truncate(before.size)   // 回滚
      throw error
    }
  }
}
```

### 7.3 崩溃恢复

```
读取时：
1. 逐行读取，JSON.parse 失败 → 说明是撕裂的末尾行 → 丢弃该行及其后所有内容
2. 检查最后一条事件：
   - 是 turn/start 但没有对应 turn/end → 补一条合成 turn/end
     reason: { kind: 'aborted', reason: { kind: 'interrupted' } }
   - 是 tool/call 但没有 tool/result → 补一条合成 tool/result
     isError: true, content: [text('tool outcome unknown after interruption')]
3. 检查每条 assistant/message 是否有对应结束
```

dsh：`packages/core/session/src/repair.ts` 的 `openTurnClosers()`

**补 closer 为什么必要**：否则恢复后的日志"有 call 无 result"，下一步 `deriveMessages()` 会派生出协议非法历史——模型可能直接报错。

---

## 8. 一次完整的追加与推导时序

```mermaid
sequenceDiagram
  participant Agent as TurnLoop
  participant Sess as Session
  participant Surf as Surface
  participant Pers as Persistence
  participant Sub as 订阅者(server)

  Agent->>Sess: append('turn/start', {turn:1})
  Sess->>Sess: seq = 1
  Sess->>Surf: accept(event)
  Note over Surf: 非 surface 事件，忽略
  Sess->>Pers: enqueue(event)
  Sess->>Sub: emit('session/event')

  Agent->>Sess: append('user/message', msg)
  Sess->>Surf: accept(event)
  Surf->>Surf: nodes.push(seq=2)
  Sess->>Sub: emit('session/event')

  Note over Agent: 准备请求
  Agent->>Sess: deriveMessages()
  Sess->>Surf: deriveMessages(log)
  Surf-->>Agent: [userMsg]  ← 只有 1 条，turn/start 不产生消息

  Agent->>Sess: append('assistant/message', {msg, stream})
  Sess->>Surf: accept → nodes.push(seq=3)
  Agent->>Sess: deriveMessages()
  Surf-->>Agent: [userMsg, assistantMsg]
```

---

## 9. 错误类型

```ts
export class SessionFormatError extends Error {}      // 格式不可读
export class SessionLockedError extends Error {}      // 并发写
export class SessionCorruptedError extends Error {}   // 校验失败
```

**三种错误必须区分**：可读但被锁（`Locked`）、完全无法理解（`Format`）、能读但有损坏（`Corrupted`）。恢复策略完全不同。

---

## 10. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| 代际共存 v0…v4 + 逐级迁移链 | 单一 `v1`，无迁移 |
| zstd 多帧压缩 | 纯文本 JSONL（不压缩，便于学习时直接看） |
| Worker 线程校验 | 主线程同步校验 |
| `steady` 代际选择 + 排他发布 | 简化为单文件 |
| Stated 常量 | `SESSION_FORMAT_VERSION = 1` |
| 投影 seam（`ctx.sessionProjections`） | **不做**（本实现 UI 直接消费原始事件） |
| `SessionMessageProjection` | 不做 |
| 文件锁（flock） | 进程内单写者 + 启动时检查锁文件存在性 |

---

## 11. 验收标准

1. **追加与推导**：写 `user/message` + `assistant/message`，`deriveMessages()` 返回 2 条。
2. **非 surface 事件不产生消息**：`turn/start`、`step/start`、`tool/call` 都不进历史。
3. **空消息跳过**：`assistant/message` 只有 usage → 派生 `null` → 不进历史。
4. **replace**：追加 5 条消息，再追加一条带 `surfaceOp.replace(2,5)` 的 → 推导出 3 条（第 1 条 + 替换条）。
5. **增量正确性**：连续推导 3 次，结果一致；只在有新节点时变化。
6. **`ignorable` 拒绝**：读取未知类型且无 marker → 抛 `SessionFormatError`。
7. **崩溃恢复**：手工制造"有 turn/start 无 turn/end"的文件 → 打开后补出合成 `turn/end`。
8. **路径安全**：SessionId 为 `"../evil"` 时 `encodeSegment` 产生安全路径。
9. **回归自检（方案 C 的测试版）**：写 100 条随机事件 → 关闭 → 重开 → 第二次推导与第一次**逐字节相同**。

**第 9 条是理解"事件溯源"的最强证据** —— 它证明"状态 = 事件序列的函数"。

---

## 12. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `SessionEventMap` | `packages/core/session/src/types.ts:282` |
| `SessionEvent` 判别联合 | `packages/core/session/src/types.ts` |
| `SESSION_FORMAT_VERSION` | `packages/core/session/src/types.ts:90` |
| Surface 与 `deriveMessages` | `packages/core/session/src/surface.ts` |
| 崩溃修复 | `packages/core/session/src/repair.ts` |
| JSONL 持久化 | `packages/session/session-persistence-jsonl/` |
| 投影 seam | `packages/session/session-projection/src/index.ts` |
