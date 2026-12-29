# dsh 五大机制运行详解：智能体 / 记忆 / 任务 / 工具 / 沙箱

> 配套文档：[dsh-architecture-design.md](./dsh-architecture-design.md)（总体架构与方案设计）
> 本文回答一个问题：**这五样东西在 dsh 里到底是怎么跑起来的？**
> 每个机制都按同一结构展开：**职责边界 → 数据结构 → 一次运行的时序 → 关键代码 → 失败与边界**。
> 所有引用路径相对仓库根 `D:\4-MyProject\dsh`。

---

## 前置：五个机制的相互关系

先建立全局图景，否则单看任何一个都会觉得悬空。

```
                     ┌──────────────────────────────────────┐
                     │  智能体 Agent（驱动器 ReactLoopAgent） │
                     │  决定"做不做、做几步、何时停"          │
                     └──────┬───────────────────┬───────────┘
                  读历史 │                      │ 发起调用
                     ┌────▼─────┐          ┌────▼─────────┐
                     │ 记忆      │          │ 工具 Tools    │
                     │ Session   │◄─────────┤ 注册表+流水线 │
                     │ 日志+投影 │  结果写入 │              │
                     └──────────┘          └────┬────┬────┘
                        ▲                       │    │
                        │ 持久事件              │    │ 需要更宽权限
                  ┌─────┴──────┐        ┌───────▼──┐ ┌▼──────────┐
                  │ 任务 Task   │        │ 沙箱      │ │ 审批       │
                  │ todo/plan/  │        │ 文件效果  │ │ fail-closed│
                  │ jobs/goal/  │        │ 限制器    │ │           │
                  │ schedule    │        └──────────┘ └───────────┘
                  └────────────┘
```

四条贯穿关系：

| 关系 | 说明 |
|---|---|
| 智能体 → 记忆 | 智能体**不持有**历史，每步都从日志 `deriveMessages()` 重算 |
| 工具 → 记忆 | 工具执行前后的每个事实都成为持久会话事件，否则模型看不见 |
| 沙箱 → 工具 | 沙箱不拦截系统调用后置，而是**改写 argv**：把命令包一层再交给 subprocess |
| 任何 → 失败 | 全部 fail-closed，绝不降级放行 |

---

# 一、智能体（Agent）

## 1.1 职责边界

| 管 | 不管 |
|---|---|
| 何时开轮次、开几步 | 上下文里放什么内容（system-prompt 管） |
| 什么时候停 | 历史从哪来（session 管） |
| 取消与恢复 | 具体怎么调模型（LLM adapter 管） |
| 事件顺序与持久化时机 | 工具怎么做（tools 管） |

一句话：**智能体是"节奏控制器 + 事务边界持有者"**，不承担业务。

关键分层（这是设计上最值得学的一点）：

```
packages/core/agent        只声明契约：Agent 接口 / ctx.agents / agent/* 事件词汇
packages/core/agent-loop   唯一具体实现：ReactLoopAgent
```

**插件只依赖 `agent`，绝不依赖 `agent-loop`**。因此默认循环可被整体替换，而 UI、hook、编排器一行不用改。

## 1.2 数据结构：Phase 三态

`packages/core/agent-loop/src/agent.ts:48`

```ts
type Phase =
  | { kind: 'idle'; lastTurn: number }
  | { kind: 'maintenance'; abort: AbortController; lastTurn: number; wakeRequested: boolean }
  | { kind: 'running'; abort: AbortController; turn: number; step: number; wakeRequested: boolean }
```

- `status` 对外只有 `idle | running` 两种值 —— **维护任务不算第三种状态**，但它独占"真正的空闲相位"，期间不会开轮次。
- 每个 Phase 自带 `abort`。**换新轮次就换新 controller**，旧 controller 上锁存的唤醒因此自动失效。
- `wakeRequested` 是**唤醒闩存**：调度器正在跑或已被 abort 时到达的唤醒先锁存，等收敛后再重放。

为什么需要闩存？因为用户可能在模型还在流式输出时又发一条消息。若无闩存，要么丢失、要么并发开轮次；闩存让它"排队到当前轮次收尾后立即续跑"。

`disposed` 原因的取消**永不锁存** —— 否则拆除得等一个模型轮次才能完成。

## 1.3 一次轮次的完整时序

`agent.ts` 的 `turn()` 方法（:298）。我把源码直接翻译成流程：

```
turn(turn = phase.turn + 1)
├─ session.append('turn/start', {turn})          ← 持久事实，先落日志
└─ while (true):
     step = phase.step + 1
     decision = await preStep(target, {turn, step})     ← agent/pre-step waterfall
     ├─ reject                → turnEnds = blocked，turn 无 step 直接关闭
     ├─ 第一批为空（step 0）  → turnEnds = completed，占住边界但不花模型调用  ★
     └─ enter(messages):
          session.append('step/start')
          try:
            stepEnd = await this.step(decision)   ← 模型请求 + 工具
            if (turnEnds !== max-tokens) turnEnds = stepEnd    ★ max-tokens 粘滞
          catch e:
            把 ToolCallRecovery 收集的 pending 工具结果补记，否则 AggregateError
            throw
          finally:
            session.append('step/end')
          若 turnEnds 已定且 nextStep 队列空：
            await serial('agent/turn-stopping')   ← 自然停止的终末检查点
          若 turnEnds 已定且队列空 → break
          否则 target = 'next-step' 继续
└─ finally: session.append('turn/end', {turn, reason: turnEnds})   ← 一定有
   若还有待处理输入：换新 AbortController、清 step、返回 true 继续下一轮
```

三个细节值得单独说：

**① 空轮次不花模型调用（★）**
`agent.ts:323-330`：如果第一次 `pre-step` 被改成空，或唤醒消息被移走，

```ts
// A removed waking message or an enter decision rewritten to empty
// still owns the initial turn boundary, but it spends no model call.
if (phase.step === 0 && decision.messages.length === 0) {
  turnEnds = { kind: 'completed' }
  return false
}
```

该轮次仍然完整地写 `turn/start` 和 `turn/end`（保证日志可回放），但不发模型请求。这是"日志完整性优先于节省"的典型取舍。

**② max-tokens 粘滞（★）**
`agent.ts:343`：

```ts
// max-tokens is sticky: once any step hits the ceiling, later steps
// that complete normally must not downgrade the turn outcome.
if (turnEnds === null || turnEnds.kind !== 'max-tokens') turnEnds = stepEnd
```

假设第 1 步就触顶被截断，第 2 步（由工具结果续跑）正常完成 —— 轮次结论仍记为 `max-tokens`。**因为"曾被截断"是用户需要知道的事实，不能被后续成功掩盖。**

**③ 失败也要补记工具结果**
`catch` 块里遍历 `toolRecovery.results()` 把未写回的工具结果补记为 `tool/result`。否则下一步 `deriveMessages()` 会派生出"有 tool-call 但没有对应 result"的历史，直接破坏协议合法性与可重放性。

## 1.4 状态机与主循环

`agent.ts:252`：

```ts
private async kick(): Promise<void> {
  try {
    while (await this.turn()) {}     // 一轮接一轮，直到没有待处理输入
  } finally {
    this.setPhase({ kind: 'idle', lastTurn: turn })
    if (wakeRequested && this.inbox.hasPending) this.wakeDriver()
  }
}
```

`setPhase()` 只在 status **实际翻转**时才 emit `agent/status`，避免抖动刷屏。

## 1.5 请求装配

`step()` 内部把"一次模型调用"拆成能被插件拦截的几个点：

| 阶段 | 事件 | 能力 |
|---|---|---|
| 决定这一步接纳什么输入 | `agent/pre-step`（waterfall） | **权威** reject / enter，改写消息内容 |
| 决定路由与参数 | `agent/request`（waterfall） | 换 provider / model / effort |
| 准备调用 | `ctx.llm.prepareCall()` | 绑定**一个 adapter generation**，拿回 contextWindow/默认值/重试策略 |
| 提交系统提示与用户消息 | 逐节点 reconcile `system/message` | 任一异步阶段取消则**都不提交** |
| 流式 | `llm/stream`（waterfall） | 短路调用，或改路由 |
| 失败 | `agent/request-error`（waterfall） | 返回 `{kind:'retry'}` 即重试 |

**prepareCall 的两条硬约束**：
1. **只能 dispatch 一次**（再调即 `INVALID_PREPARED_CALL`）。
2. `options` 里的 call-config 必须等于 `config`。

目的很明确：让"物化的默认值"和"实际发出去的请求"不能漂移，也防止 HMR 或设置切换把**一代**能力嫁接到**另一代**端点上。

## 1.6 取消与重试

**取消是协作式的**。`cancel(cause)` 先清 inbox（除非 `keepInbox`），再 `abort(cause)`。首个 cause 胜出；`abortedCancelCause()` 把 `AbortSignal.reason` 归一化成 `{kind:'user'|'parent'|'hook'|'disposed'}` 再进 `turn/end`。

这一步看似繁琐，但很必要：Node 的 fetch 会往 `reason` 上写 stack，直接序列化会污染日志。

**中断时记什么**（"一次 attempt 一次结算"）：

| 情形 | 持久事件 |
|---|---|
| 中断前已交付过文本 | `assistant/message{interrupted: true}` —— 已给用户的内容不能凭空消失 |
| 中断前什么都没出 | `assistant/attempt{stream}` —— 只留日志，**不进模型历史** |

`agent/assistant-stream` 的 chunk 是**瞬时的**，只有 `end` 帧的 `committed` 与持久化对应。所以进程硬中断时不会留下半个 attempt —— 重放与实时 UI 不会分叉。

**重试不重跑前置**：`agent/request-error` 返回 `{kind:'retry'}` 后，循环 `continue` 而**不重复 `pre-step`、不重复 user 消息**，只重新 prepare + reconcile 同一份已渲染的 assembly。默认策略（`llm/src/retry-policy.ts`）：5 次，覆盖 `EMPTY_RESPONSE/RATE_LIMIT/SERVER/TIMEOUT/TRANSPORT`，500ms 起指数退避 +10% 抖动、上限 10s。

## 1.7 失败与边界

- 所有失败**结构化**：`turn/end.reason` 里的 `error` 永远是 `LlmFailure`（`UNKNOWN` 兜底 + `errorChain` 文本），插件不必解析自由文本。
- `turn/end` 写在 `finally` 里 —— **任何退出路径都会关闭轮次**。
- 中断的轮次若没被后续事件封住，由 `session/repair.ts` 的 `openTurnClosers()` 在下次打开时补合成 closer。

---

# 二、记忆（Session / Memory）

## 2.1 一句话定义

dsh 的"记忆"**不是**向量库、不是 RAG —— 而是**一份只追加的事件日志**。模型看到的上下文**每一次都从日志重新推导**。

这条设计的好处是连锁的：崩溃恢复、fork、重放、跨端一致，全都免费获得。代价是：**任何让模型看见的东西都必须先落日志**。

> 硬规则：**模型可见 ⟺ 已记录**（Model-visible ⟺ logged）

## 2.2 三层结构

```
┌─────────────────────────────────────────────────┐
│ ① 事件日志（append-only）                        │
│    SessionEventMap：turn/start, step/start,      │
│    user/message, system/message, assistant/…,    │
│    tool/call, tool/result …                      │
├─────────────────────────────────────────────────┤
│ ② Surface（表面）+ 投影                          │
│    SurfaceManager：哪些事件产生了消息、按什么顺序 │
│    deriveMessages()：日志 → 模型历史              │
├─────────────────────────────────────────────────┤
│ ③ 持久化（JSONL + zstd，代际共存）                │
│    可回放性兜底                                   │
└─────────────────────────────────────────────────┘
```

## 2.3 事件如何扩展：TypeScript 声明合并

核心在 `packages/core/session/src/types.ts:282` 声明基础事件；**任何包都可以扩充**：

```ts
// packages/core/tools/src/types.ts —— 工具包直接往会话事件表里加类型
declare module '@deepseek-ai/dsh-session/types' {
  interface SessionEventMap {
    'tool/ptc-dispatch-start': PtcDispatchStartEventData
    'tool/ptc-dispatch': PtcDispatchEventData
  }
}
```

同一手法贯穿全仓：`TurnEndReasonMap`、`FinishReasonMap`、`ContentBlockMap`、`SessionProjectionStateMap` 都是可合并扩展的 map。

**判别联合在编译期就禁掉非法组合**：

```ts
export type SessionEvent<T> = {
  [K in SessionEventType]: {
    type: K; seq: SessionSeq; time: number; data: SessionEventMap[K]; ignorable?: true
  } & (K extends SurfaceEventType ? SurfaceIntent<K> : { surfaceOp?: never; sourceEventSeqs?: never })
}[T]
```

`SurfaceEventType` 只有 5 个（system / developer / user / assistant message + tool/result）。**非表面事件在类型层面就禁止携带 `surfaceOp`** —— 你不可能"错把 turn/start 当成一条消息加进历史"。

## 2.4 `ignorable`：兼容性的默认值方向

```ts
/** 当读者不认识该事件类型时，能否跳过它继续重建会话 */
ignorable?: true
```

规则：**不认识的类型若无此标记，读者必须拒绝重建会话。**

方向很关键 —— 默认**不**可忽略。忘记标 marker 的代价只是"多拒绝一次"，而如果默认可忽略，代价是"静默地续一个残缺会话"。**宁可过度拒绝，不可静默丢弃。**

## 2.5 一次推导：`deriveMessages()`

`SurfaceManager`（`packages/core/session/src/surface.ts`）维护"产生了消息的事件"的有序节点表，每次 append 记录 `surfaceOp: 'append' | {op:'replace', startSeq, endSeq}`。

```ts
deriveMessages(): Message[] {
  const surface = this.surface; const nodes = surface.nodes; const generation = surface.contentGeneration
  if (generation !== this.derivedGeneration) {   // 有 replace 或 message projection → 整表重建
    this.derived = []; this.derivedNodes = 0; this.derivedGeneration = generation
  }
  for (const seq of nodes.slice(this.derivedNodes)) {   // 否则只追加新增节点
    const msg = this.deriveEventMessage(this.log[seq]!); if (msg) this.derived.push(msg)
  }
  this.derivedNodes = nodes.length
  return [...this.derived]     // 新数组，共享 deep-frozen 的 Message 对象
}
```

两个性能要点：
- 纯尾部增长是 **O(新节点)**，长会话每步几乎零成本。
- 返回**新数组但复用冻结的 Message** —— 调用方拿不到可变引用，不会踩到缓存。

细节：空内容的 `assistant/message`（max-tokens 只带 usage）派生出 `null`，**不进历史**。

## 2.6 记忆的四种"写"路径

| 谁 | 怎么写 | 出现在历史里吗 |
|---|---|---|
| 用户 | `user/message` | 是 |
| 智能体注入上下文 | `agent.inject()` → 下一次获准请求 → `user/message` sync | 是（因为是 user 角色，可被压缩，且不污染 system 前缀） |
| 压缩 | `user/message` + `surfaceOp:{op:'replace', startSeq, endSeq}` | 是（替换掉旧区间） |
| 插件改写历史 | `SessionMessageProjection.project()` | 是，但**只能改内容，不能改节点身份/成员** |

第四条最精妙：插件能"改写"历史（如图像超预算时换成占位符），却不会破坏结构。身份与内容是两回事。

## 2.7 记忆的"压缩"：token 压力驱动

记忆不是永久的 —— 靠近上下文上限时会压缩。触发点有两个，都在 `packages/compaction/compaction-basic/src/index.ts`：

**触发点 A：每步之前检查 token 压力**（挂在 `agent/pre-step`）

```ts
const result = await this.compactIfNeeded(agent, 'pressure', signal)
```

阈值计算（`config.ts:191`）：

```ts
const thresholdTokens = Math.floor(Math.min(
  contextWindow * policy.thresholdRatio, ...
))
```

即"上下文窗口 × 比例"与其它约束取小。预算不足时**在配置校验阶段就报错**，而不是运行时眼花：

```
... of its ${contextWindow}-token context window, leaving no message budget;
configure the adapter model's contextWindow above the effective request maxTokens
```

**触发点 B：溢出错误后压缩重试**（挂在 `agent/request-error`）

```ts
if (failure.code !== CONTEXT_WINDOW_EXCEEDED_CODE || signal.aborted) return next()
...
if (retries >= policy.maxOverflowRetries) return next()
result = await this.compactIfNeeded(agent, 'context-overflow', signal)
```

有重试上限；一次成功的响应会重置计数（`assistant/message` 事件监听）。若压缩在进行中部分失败但已产生**持久表面进展**，保留进展并重试，不因第二阶段的异常丢弃已有成果 —— 除非被取消。

**压缩时保留什么**（`region.ts`）：
- 最近的 `retainTokens` 保留。
- **区域边界必须保持 tool-call / tool-result 配对**，宁可多保留一条也不拆散配对。这是"历史合法性优先于压缩率"。
- 三个 `compaction/*` 事件（start / end / 等）**只入日志，不进模型上下文**；摘要本身走 `user/message` + `replace`。

**崩溃安全**：`start`/`end` 包住整个操作，崩溃留下可检测的孤儿锁。

## 2.8 持久化：代际共存

`packages/session/session-persistence-jsonl`：

| 方面 | 做法 |
|---|---|
| 路径 | `<root>/--<normalized-cwd>--/<encoded-id>/session.vN.jsonl[.zstd]` |
| SessionId 安全 | 先 `encodeSegment()` 单段转义（防 `../`、NUL、跨平台冲突） |
| 帧格式 | **多条独立 zstd frame**：头一行一帧、每批 append 一帧、带 checksum |
| 不压缩时 | 纯文本 JSONL，可被外部工具直接消费 |
| 惰性写 | `create()` 不写盘；首个 append 用 no-overwrite 发布 header+首批并 fsync |
| 吞吐 | 每批 append + fsync，失败**回滚到先前长度** |
| 不可变 | **已提交事件永不重写** |
| 版本 | `SESSION_FORMAT_VERSION = 4`，单调整数；迁移链强制 `to === from + 1`，每一步必须存在 |
| 代际选择 | 同目录共存 v0…v4，**运行时选数字最高的一代** |
| 写打开迁移 | 单遍解码+迁移 → 临时文件分块编码 → Worker 线程校验 → 重查 source revision → **排他发布**，**源文件字节不变** |
| 读打开 | **不发布升级**（只读不产生副作用） |

崩溃后的状态：中断的最后一 turn 保留（经 `openTurnClosers()` 补合成 closer，错误码 `TOOL_NOT_STARTED` / `TOOL_OUTCOME_UNKNOWN`）；残缺末行丢弃；残缺末帧**只取完整解码记录**。

## 2.9 边界

- **记忆不会自动变聪明**：没有语义检索、没有自动总结成知识库。跨会话的"引用"是显式能力（`session-reference`），不是隐式召回。
- **压缩无法解决"单条不可分割的巨型工具调用"** —— 文档明说。
- 压缩**不能减少 system prompt、tools、session prefix**，因为那些是缓存前缀。

---

# 三、任务（Task）

## 3.1 为什么叫"任务"而不是"待办"

dsh 把"要做的事"拆成**五个不同层级、互不替代**的机制。它们经常被混为一谈，但职责边界很清晰：

| 机制 | 时间尺度 | 谁持有 | ctx 键 | 是否持久 |
|---|---|---|---|---|
| **Todo** 待办清单 | 当前会话内 | 会话 | 无（走 `todo/write` 事件） | 是 |
| **Plan** 计划模式 | 一次交互 | 会话 | `ctx.planMode` | 是（协作状态） |
| **Job** 后台任务 | 异步、跨轮次 | 进程 | `ctx.jobs` | 否（进程内） |
| **Goal** 完成目标 | 跨轮次、跨重启 | 会话 | `ctx.goals` | 是（**不调度**） |
| **Schedule** 定时任务 | 墙钟时间 | Host | `ctx.schedule` | 是 |
| **Subagent/Workflow** | 一次委派 | 父 Agent | `ctx.subagents` / `ctx.workflowEngine` | 本地子会话可续 |

关键设计态度：**Go 的目标不调度工作**、**Plan 只引导不限制**、**Todo 无 UI 由宿主渲染**。每一层只做一件事。

## 3.2 Todo：整表替换的极简设计

`packages/todo`。核心是 `todo_write` 工具 + `todo/write` 会话事件。

三个设计决定：

1. **每次整表替换，不做增量**。模型容易做出"漏删 / 错改"的增量操作；整表替换让状态永远是自洽快照。
2. **走会话事件而非内存** —— 跨轮次、重开会话都还在。
3. **包本身不渲染 UI**。它只提供数据，宿主自己决定怎么显示"当前计划"。这符合 dsh "Host 状态 → Remote → Client 模型 → UI"的单向依赖。

## 3.3 Plan：引导而非限制

`packages/plan`，`ctx.planMode`。`/plan` 进退，`exit_plan_mode` 提交计划待审。

**关键立场：Plan 模式里所有工具仍然可用。** 它是"部署定义的指导语"，让模型先探索再写代码，**不是**一个权限闸门。

原因写得很直白：真正的硬限制交给**沙箱 + 审批**，Plan 模式不该和它们争职责。如果 Plan 也要锁工具，就会产生两套互相打架的权限逻辑 —— 而"两套逻辑"正是绕过点所在。

## 3.4 Job：后台任务的三个约束

`packages/jobs`，`ctx.jobs`。

| 约束 | 做法 | 为什么 |
|---|---|---|
| id 形态 | `<kind>-<uuid>` | 人能看懂种类，机器能保证唯一 |
| 所有权 | fence 到 **Agent 会话** | 别的会话不能停你的任务 |
| 完成通知 | **会话内推送**，不轮询 | 轮询浪费模型步数 |
| 输出 | 环形缓冲，**人可看但不自动进模型上下文** | 模型读大输出会撑爆上下文 |

最后一条最重要：后台任务跑出来的东西**不会自动被模型"读到"**，需要显式取用。这是对上下文预算的保护。

## 3.5 Goal：目标不调度工作

`packages/goal`，`ctx.goals`。**每个会话一个持久目标**。

状态演进：`active / paused / blocked / complete`，按修订号递增，`blocked` 必须保留原因。

三个刻意约束：

1. **目标只记录完成状态，不调度**。真正把 active 目标变成连续轮次的是 `goal-round-driver`。分开的理由：状态与调度是两类失败来源，混在一起时"目标没进展"难以归因。
2. **自动继续必须单独开启**。目标激活态 `armed/disarmed` **有意不参与持久回放** —— 恢复或 fork 后只有经人类授权的 `/goal` 才重新武装。防止"重启后 agent 自己接着干"。
3. **只有真正进入模型历史的轮次消耗 Goal Round 配额**。无关的人类对话不消耗。

## 3.6 Schedule：Host 持有的定时器

`packages/schedule`，`ctx.schedule`。一次 / 固定间隔 / 每日 / 每周 / cron。

- **Host 持有**，跨 Host 重启。
- 到期以**普通后续消息**投递到原会话 —— 不是推送、不是邮件、不是新会话。
- 删除需确认。

## 3.7 编排类任务：Subagent 与 Workflow

虽不是"任务清单"，但同属"任务"范畴：

**Subagent**（`ctx.subagents`）：七种 provider 统一 `startActivation`，capabilities（agentOptions / agentPreset / outputSchema / depthLimit）在**真正启动前**校验。两个关键区分：

| 维度 | 选项 | 含义 |
|---|---|---|
| 历史 | `spawn-in-process` / `fork-in-process` | 全新 vs 继承父已完成历史 |
| 结果去向 | `delivery:'parent'` / `'caller'` | 作为父的新消息（会进上下文）vs 只返回值（不污染父） |

**Workflow**（`ctx.workflowEngine`）：**单一引擎**，脚本是**纯 JS 数据** `{script, meta, args}`。

```js
// 脚本内可用：agent() / parallel() / pipeline() / phase() / log()
// 顶层 await + return <json>
```

两条纪律：
- `meta` **先 schema 校验，绝不求值脚本只为拿 meta**。
- 误用抛 `fatal: true`，`parallel/pipeline` **重新抛出** —— 拼错选项必须炸掉整个脚本，**不能退化成"某个子任务返回 null"**。`null` 只保留给子 Agent 本身失败。

## 3.8 一次典型的多层协作

```
用户："把这个功能做完"
 ├─ 模型建 todo_write 清单（Todo）
 ├─ 模型 spawn 两个 subagent 分别调研（Subagent, delivery:caller）
 │   ├─ 父 Agent 同时跑一个长测试（Job, 后台）
 │   └─ 父 Agent 继续规划（Plan 引导）
 ├─ subagent 结果返回 → 作为工具结果进上下文（工具 → 记忆）
 ├─ job 完成 → 会话内通知（不进上下文，需显式取用）
 └─ 全部完成 → `/goal complete`（Goal：只记状态）
```

每一层都只做自己那一件事，**谁都不越界**。这是这套设计最值得抄的地方。

---

# 四、工具（Tools）

## 4.1 两个半边：注册表 + 流水线

`packages/core/tools`，`ctx.tools`：

| 半边 | 解决的问题 |
|---|---|
| **注册表** | 某个 agent 能看见哪些工具（作用域化 + 遮蔽 + restrict） |
| **流水线** | 一次调用经过哪些关卡、谁能改写、谁只能否 |

## 4.2 作用域化的可见集

```ts
register(definition)        // 注册
restrict({allow, deny})     // 过滤继承面（只在 scoped context 可用）
guard(fn)                   // 单调守卫
schemas(scope?)             // 给模型的 schema
executionMode(exec)         // 并发分类
```

可见集计算：`ScopedLayers.chainLayers(scope)` **逐层继承，近祖遮远祖**，最后叠加本层注册。

**`restrict()` 的关键细节**：

```ts
// 只过滤"继承面"，不剥离本层注册
```

如果 restrict 连本层注册也过滤，子 agent 给自己注册的结构化输出工具会被**自己的**能力过滤器干掉。这个 bug 很隐蔽，dsh 在注释里专门标出。

**`deferLoading`**：schema 可以先不发给模型，等模型用加载工具取回 —— 工具很多时的上下文预算技巧。

## 4.3 `ToolDefinition`：强制规范输出

```ts
interface ToolDefinition extends ToolSchema {
  readonly output: ToolOutputDefinition     // {schema, render(args,value), presentationMeta?}
  execute(args: unknown, exec: ToolRunContext): Promise<unknown>   // 只返回规范 JSON 值
  projectContent?(exec, result): ContentBlock[] | undefined        // post 之前安装
  finalizeContent?(exec, result): ContentBlock[] | undefined       // 纯内容不变量，全纯不抛
  timeoutMs?: number                   // 永不下发模型
  isConcurrencySafe?(args): boolean    // 只有严格 true 才并行；抛错/缺省 = 独占
  presentCall?(args): ToolCallView | undefined      // 纯函数，流式与重放都能调
  presentResult?(args, result): ToolResultView | undefined
}
```

逐条解释设计意图：

| 字段 | 意图 |
|---|---|
| `output` **强制** | 工具不能说"我返回任意东西"；输出 schema 是契约的一部分 |
| `execute` 只返回规范 JSON | 副作用与结果表达分离，结果必须可序列化 |
| `timeoutMs` 永不下发模型 | **计时与终止分离**：模型不该知道超时值是 120s 还是 30s，否则会针对性绕过 |
| `isConcurrencySafe` 缺省 = 独占 | **失败方向正确**：不确定能不能并发，就不并发 |
| `presentCall` / `presentResult` 是纯函数 | UI 渲染可重放：流式时调一次、重放时再调一次，结果一致 |

## 4.4 流水线全貌（顺序即语义）

```
模型输出 tool-call block
  │
  ├─ tool/call 事件（先记录，再执行）        ← 失败时才有可引用的 callSeq
  ├─ UI 卡片 presentCall(args)
  │
  ├─ tools/pre-execute（waterfall：allow | deny | cancel | ask）
  │    └─ ask → ctx.approval 一次性审批
  │         缺失 / 取消 / 拒绝 / 抛错 → 一律 deny（绝不 fail-open）
  │
  ├─ 单调 guards（只能 deny，不能推翻 deny；global 先于 scope 链）
  │
  ├─ tools/execute（around：超时 / 重试 / 指标）
  │   只能换 exec.signal，注册表会重新融合原调用者 signal → 中间件无法切断用户取消
  │
  ├─ 工具体 execute()
  │   └─ fs 写改 → fs/write-intent / fs/edit-intent
  │       → fs-observation-policy：未读就编辑 → FS_NOT_OBSERVED
  │
  ├─ projectContent（execution-prepared 文本与图像）
  ├─ tools/post-execute（accept | block + additionalContexts）
  ├─ 外层规范化（pipeline / 快照抛错 → isError）
  ├─ finalizeContent（最后一次纯内容不变量）
  └─ tools/result（同步 emit，冻结无损 JSON）→ tool/result 事件
```

### 为什么是"waterfall + 单调守卫"两层？

这不是重复，是**职责分工**：

| 层 | 能力 | 用途 |
|---|---|---|
| `tools/pre-execute` waterfall | 可 allow / deny / cancel / ask，可读可写上下文 | 需要"看情况决定"的策略：hook、权限、沙箱模式 |
| 单调 guards | **只能 deny 或弃权**，顺序不可重排 | 必须生效的安全底线 |

第二层不能推翻第一层的 deny，只能继续 deny。**顺序不可重排**意味着后注册的安全守卫不会被前面的"允许"挤掉。

### `cancel` 与 `deny` 为什么要分开

两者语义不同：
- `deny` = "策略不允许"
- `cancel` = "这次不做了"（调用方主动撤回）

混在一起时，模型无法区分"我被拒绝了"和"这被取消了"，会做出错误的后续动作（比如换个写法重试一个本不该做的操作）。

### 为什么排除"参数改写"

流水线**不允许**改写工具参数。原因：**参数已经记录并展示给用户了**。如果中途能改写，模型看到的是 A、实际执行的是 B —— 这直接破坏了"模型可见 ⟺ 已记录"。

## 4.5 并发：分类、滚动池、按序提交

`packages/core/agent-loop/src/tool-calls.ts:114`：

```ts
/**
 * Run one exclusive barrier or parallel pool. Later calls are reclassified
 * before start; an exclusive reclassification waits for the current pool to
 * drain and remains for the caller's next barrier. Results and contexts commit
 * in model order.
 */
```

三个机制：

1. **分类**：`ctx.tools.executionMode(exec)` 先分 `exclusive` / `parallel`；exclusive 单独成 barrier。
2. **重新分类**：`startCall` 前**再读一次** —— 因为注册表可能在调度过程中变了。
3. **按序提交**：

```ts
// `committed` advances only across contiguous model-order slots.
const commitReady = async (): Promise<void> => {
  while (committed < group.length) {
    const slot = slots[committed]
    if (slot === undefined) break     // 前面还没完成，后面即使完成了也不提交
    ...
    appendToolResult(session, turn, step, call.block, result, callSeqs[committed]!)
    ...
    committed++
  }
}
```

**dispatch 可以重叠，但结果提交严格按模型顺序。** 这样历史里永远是"call1, result1, call2, result2"，即使 call2 先跑完。这保证了：

- 日志可回放、可读；
- 工具结果与其 call 相邻（模型不用跳着找）。

`abort` 时为**未启动**的 call 补记合成错误结果，保证每个 call 都有对应的 result。

## 4.6 PTC 模式：另一种折叠

`mode: 'ptc'` 时，模型只能直调 `run_code`。其它名字的直调**在进入策略流水线之前**就被确定性拒绝为 `UNKNOWN_TOOL`。

注释："**绝不让策略监听去审批一个注定失败的调用**。"

理由：如果让流水线先跑一遍再拒绝，hook 与审批会看到大量无意义请求，日志被污染，用户还可能被喂一堆"需要批准"的提示。**在流水线之前拒绝**是更干净的做法。

子调用带 `parent` token、记 `tool/ptc-dispatch-start` / `tool/ptc-dispatch`（只入日志），且**不带 `additionalContexts`** —— 保持 call 与 result 相邻。

## 4.7 边界

- **参数不可改写**（v4.4）。
- **`deferContext()` / `concludeTurn()`**：叶工具可铸造新上下文，在 `tool/result` **之后**按调用顺序以 FIFO 注入 `user/message`。`concludesTurn` 只存在于成功结果上。
- 工具名在 PTC 模式下受到强约束。

---

# 五、沙箱（Sandbox）

## 5.1 定位：同世界限制，不是隔离

先说清楚它不是什么东西：

> **same-world confinement**：进程仍与宿主共享内核与文件系统。需要整个环境隔离时，用容器、microVM 或远程执行器。

所以 dsh 的沙箱**只限制文件写入效果**，不隔离网络、不隔离进程可见性（虽然 Linux 侧加了 PID namespace）、不限制读取。

`SAFETY.md` 的措辞也很直白：沙箱与审批只**降低**风险、不保证隔离，**不得作为不可信工作负载的唯一安全控制**。

## 5.2 三种模式

| 模式 | 含义 |
|---|---|
| `read-only` | 不写，只读 |
| `workspace-write` | 只写工作区（+ 后端承诺的临时区） |
| `danger-full-access` | **不调用 `ctx.sandbox`**，直接 spawn |

只有前两种会到达 provider。第三种是"完全不经过沙箱"。

## 5.3 核心机制：改写 argv，不是拦截 syscall

这是理解 dsh 沙箱的关键。服务契约（`packages/sandbox/sandbox/src/index.ts:177`）：

```ts
abstract confine(
  argv: readonly string[],
  policy: SandboxPolicy,
  signal?: AbortSignal,
): Promise<ConfinedArgv>
```

**输入是 argv，输出是新的 argv。** 然后把新 argv 交给 `ctx.subprocess` 去 spawn。

```
tool-bash → ctx.shell (bash-sandbox) → ctx.sandbox.confine(argv, policy)
                                         │
                                         ▼
                                  受限 argv（如 bwrap --ro-bind / / --bind ws ws -- cmd）
                                         │
                                         ▼
                                   ctx.subprocess.spawn(受限 argv)
```

这样做的好处：
- **不依赖内核模块或 LD_PRELOAD**，可移植、可测试；
- 命令的执行者仍是真实的 shell，模型行为不变；
- 无法通过"忘记包装某个 API"绕过 —— 只有一条出口。

## 5.4 逐平台选择链与探针

`packages/sandbox/sandbox-local/src/index.ts`（"先平台、后探针"）：

| 平台 | 链 | 探针 |
|---|---|---|
| Linux | `bwrap` → Landlock 回退 | `bwrap <profile> -- true` 是否 exit 0 |
| macOS | Seatbelt（SBPL） | 用真实的 `read-only` profile 跑一次 |
| Windows | ACL 受限令牌 + capability SID | 用 read-only（零授权）跑 runner |

**探针是功能性的**：不是"检测到二进制存在就算能用"，而是**用真实 profile 跑一次**。注释解释得很清楚：某些环境下 seatbelt 存在但不可用，功能性探针才会正确判定 `unusable`。

## 5.5 各平台的真实细节

**Linux / bwrap**：
- 只读宿主根 + 全新 `/dev`
- `--unshare-pid` 私有 PID 命名空间 —— **防止通过 procfs 的 magic link 绕过挂载限制**
- `workspace-write` 额外加临时 `/tmp` 与可写工作区 bind

**Linux / Landlock 回退**：
- 来自原生 addon 的 `landlock-run`
- 298 行 `main.c`，只依赖 libc，**自带 Landlock UAPI 定义**（摆脱工具链头文件版本差异）
- **自限制后再 exec**：规则集在建号后跨 `execve` 继承
- **无法创建或内核不强制执行时，非零退出且不 exec** —— fail-closed 的物理实现

**macOS / Seatbelt**：
- allow-default + `(deny file-write*)` + 写白名单
- 每个根**必须规范化** —— Seatbelt 按解析后真实路径匹配，`/tmp` 实际是 `/private/tmp`

**Windows / ACL**：
- 受限令牌 + capability SID，`WRITE_RESTRICTED` 取写权限交集
- 每 workspace 一个确定性写 SID + 常驻 ACE
- 每 session 一个**随机私有** temp 目录 + 独立 SID + 可撤销 ACE
- **每次新建 provider 都换新 temp 路径与 SID** —— 崩溃残留的授权不会作用到恢复后的会话
- 报告 `partial`：NTFS 硬链接跨路径指向同一文件对象、读不受限、被其它 AppContainer 工具 ACL 过的树不可读

## 5.6 `full` 与 `partial`：把不确定当事实报出来

```ts
/**
 * Enforcement completeness for this host. `partial` means an active backend or
 * ......
 */
```

消费者（工具层、UI）能读到 enforcement 完整度，并据此**拒绝执行或向用户暴露差异**。

这是整个仓库最清醒的一条设计：**不宣称统一保证**。Windows 的 `partial` 就是 `partial`，不会写着 "supported" 然后让人以为和 Linux 一样。

## 5.7 拒绝、升级与审批

**被拒绝时的表现**：

```
[sandbox: file access denied under <mode> mode]
```

同时附带升级提示。工具描述里明确规定：**"a policy denial: do not retry another way"** —— 被沙箱拒绝后换个写法重试，是被明令禁止的（这正是绕过的典型路径）。

**升级路径**（`packages/shell/tool-bash/src/index.ts`）：

```ts
get('sandbox_permissions')      // 如 'danger-full-access'
get('justification')            // 一句话说明为什么这条命令需要更宽的权限
```

两条关键约束：

1. **阶梯是封闭的、执行期校验的**：`read-only → workspace-write / danger-full-access`，`workspace-write → danger-full-access`。**绝不写进工具 schema 的枚举** —— 否则等于教模型怎么申请提权。
2. **需人工批准，且只对这一调用生效**（`allowed-once`）。

代码里还有两条细节（`tool-bash/src/index.ts:82-88`）：

```ts
// 申请"当前已经是"的权限 → 直接放行，不打扰用户（重复模式无意义）
if (args.sandbox_permissions !== undefined && args.sandbox_permissions === effectiveMode) return

// 只有"申请了更宽权限"时才要求理由；单纯说明意图不算申请
const justification = args.sandbox_permissions === undefined && args.justification?.trim() === ''
  ? undefined
  : args.justification
validateEscalationArgs(args.sandbox_permissions, justification)
```

`validateEscalationArgs()` 负责校验"申请了权限但没有理由""理由不是一句话""申请了不在阶梯内的模式"等情况 —— 即**把策略校验集中到一个函数**，而不是散落在多处 `if` 里。

## 5.8 审批闸：封闭四值

`packages/interaction/user-approval`，`ctx.approval`：

```ts
type ApprovalOutcome = 'allowed-once' | 'rejected' | 'cancelled' | 'unavailable'
```

**只有 `allowed-once` 放行。** 缺失、抛错、不合规的应答者一律降级为 `unavailable` —— 这是 fail-closed 的具体实现，不是"没应答就当同意"。

其它设计：

| 设计 | 理由 |
|---|---|
| 审计对 `approval/asked` + `approval/decided` **只入日志、不进模型上下文** | 模型不需要知道"我被批准过"，但审计需要 |
| 请求**故意不带工具参数** | 参数已经流式展示过了；带一遍会导致二次渲染漂移 |
| 靠 `callId` 关联 | 身份靠 id，不靠内容 |
| 会话级策略 `ask` / `never` | `never` 在**服务内部**就返回 rejected，后注册的 `prepend` 答案者**绕不过** |

最后一条很重要：`never` 不是"UI 上不弹框"，而是**在内核处就短路**。

## 5.9 权限预设：两个旋钮的打包

`ctx.permissionPresets` 把两个**正交**旋钮打包：

| 预设 | sandbox/mode | approval/policy |
|---|---|---|
| 默认 | `workspace-write` | `ask` |
| 全权限 | `danger-full-access` | `never` |

`custom` / `auto` 保留给派生值与 Auto review 集成。

**它们是正交的**，这点值得强调：`workspace-write + never`（沙箱在，但不问）和 `danger-full-access + ask`（没沙箱，但每次都问）都是合法组合，语义完全不同。打包成预设只是**给用户一个简单的选择面**，不改变底层两个独立旋钮。

切换行为：按"选择事件 → 各自旋钮 setter"顺序落到**同一 turn**；重选等效预设不写事件。

## 5.10 fs 层的第二道闸：先读后改 + CAS

沙箱之外，文件工具还有自己的策略（`packages/fs/fs-observation-policy`）：

```ts
writeIntent(target, actor): FsWriteIntent {
  const prior = ...this.get(owner, target.targetKey)
  return prior?.kind === 'present'
    ? { kind: 'replaceIfVersion', version: prior.version }   // 读过 → 带版本 CAS
    : { kind: 'createIfAbsent' }                             // 没读过/确认不存在 → 只创建
}

editIntent(target, actor): { version: FsVersion } {
  if (!owner || prior === undefined) {
    throw new FsError(`edit requires reading "${target.displayPath}" first`, 'FS_NOT_OBSERVED')
  }
  ...
  return { version: prior.version }     // 用观测到的版本做 CAS 基础
}
```

三层语义：

| 状态 | write | edit |
|---|---|---|
| 没读过 | `createIfAbsent`（不至于覆盖未知文件） | **`FS_NOT_OBSERVED` 拒绝** |
| 读过，文件存在 | `replaceIfVersion`（CAS，防并发改） | 允许，带版本 |
| 读过，确认不存在 | `createIfAbsent` | `FS_NOT_FOUND` |

**这既是安全机制也是正确性机制**：编辑前必须读过，等于强制模型先看到真实内容；CAS 版本防止"读后文件被别人改了还被覆盖"。

实现细节：`observed` 状态以 **session 为 owner**（`WeakMap`），随插件卸载整体回收（`'fs-observation-policy observed-state teardown'`）。

## 5.11 沙箱一次拒绝的完整往返

```
1. 模型调用 bash "rm -rf /tmp/x"，参数里带 sandbox_permissions? 没有
2. tools/pre-execute → allow
3. 单调 guards → allow
4. tool-bash 调 ctx.shell(bash-sandbox).resolve(request) → Spec
5. ctx.sandbox.confine(argv, workspace-write) → bwrap ... -- bash -c "rm -rf /tmp/x"
6. ctx.subprocess.spawn(受限 argv)
7. bwrap 拒绝写 /tmp/x → 命令 stderr 出现 [sandbox: file access denied under workspace-write mode]
8. result.sandbox = { mode, enforcement, denied: true } → 记录为工具结果
9. 模型看到拒绝 + 提示
10. 模型可重试同一调用，带 sandbox_permissions: 'danger-full-access' + justification
11. tool-bash 校验阶梯 → ctx.approval.request(...) → UI 询问用户
12. 用户批准 → allowed-once → 这次调用以 danger-full-access 执行
13. 下次调用回到默认策略（allowed-once 只生效一次）
```

注意第 13 步：**批准不改变策略**。这是最容易做错的地方 —— 一旦批准就改全局模式，等于一次同意换来永久提权。

---

## 附：五个机制的"一句话对照"

| 机制 | 本质 | 核心机制 | fail 方向 |
|---|---|---|---|
| 智能体 | 节奏控制器 + 事务边界 | Phase 三态 + 唤醒闩存 + turn/end 必写 | 失败结构化，补记工具结果 |
| 记忆 | 只追加事件日志 | deriveMessages 增量投影 + 代际迁移 | `ignorable` 默认必须拒绝 |
| 任务 | 分层职责（6 种机制互不替代） | Goal 不调度 / Plan 不限制 / Job 不自动进上下文 | 目标自动继续默认 disarmed |
| 工具 | 注册表 + 流水线 | waterfall（可改写）+ 单调守卫（只 deny）+ 按序提交 | 审批缺失 = deny |
| 沙箱 | 改写 argv 的文件效果限制 | 逐平台链 + 功能探针 + 封闭升级阶梯 | 无 runner = SANDBOX_UNAVAILABLE |

## 附：最值得借鉴的七个具体做法

1. **契约与实现分包**（`agent` vs `agent-loop`）—— 让默认循环真的可替换，而不只是"理论上可替换"。
2. **`ignorable` 默认 required** —— 兼容性方向的默认值选错，代价是静默数据损坏。
3. **系统提示作为历史节点** —— 把 KV cache 的命中条件显式建模，而不是碰运气。
4. **`timeoutMs` 永不下发模型** —— 不教模型怎么绕过限制。
5. **审批 `allowed-once` 不改变策略** —— 一次同意 ≠ 永久提权。
6. **enforcement 报 `full | partial`** —— 平台差异显式暴露，不宣称统一保证。
7. **dispatch 可重叠、提交必须按序** —— 并发与可回放性可以兼得。
