# 模块 07：智能体（agent）

- 目录：`pyagent/agent/`
- 服务：`ctx.agents`
- dsh 对应：`packages/core/agent/`（契约）+ `packages/core/agent-loop/`（实现）
- **本模块把其他所有模块串起来**

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 何时开轮次、开几步 | 上下文放什么（prompt 管） |
| 什么时候停 | 历史从哪来（session 管） |
| 取消与恢复 | 怎么调模型（llm 管） |
| 事件顺序与持久化时机 | 工具怎么做（tools 管） |
| agent 的作用域生命周期 | ui 怎么展示（server 管） |

一句话：**智能体是"节奏控制器 + 事务边界持有者"，不承担业务。**

---

## 2. 契约与实现分离（最重要的结构决定）

```
pyagent/agent/
├── __init__.py
├── types.py     ── 只声明契约：Agent 协议、ctx.agents、agent/* 事件
├── registry.py  ── AgentRegistry（创建/恢复/注册）
├── loop.py      ── TurnLoop（唯一具体实现）
├── inbox.py     ── Inbox（输入队列）
└── scope.py     ── 作用域工具
```

**插件只依赖 `types.py`，绝不依赖 `loop.py`**。

这条约束让"默认循环可替换"成为事实。UI、hook、编排器都只对 `Agent` 协议编程，换掉 `TurnLoop` 它们一行都不用改。

dsh 里的对应物：`dsh-agent` vs `dsh-agent-loop`。

---

## 3. 数据结构

### 3.1 Agent 协议

```python
# 对应 dsh: packages/core/agent/src/types.ts
from typing import Protocol

class Agent(Protocol):
    id: "SessionId"
    options: "AgentOptions"
    session: "Session"
    inbox: "Inbox"
    status: "AgentStatus"
    # agent 作用域上下文：其中的注册随 dispose 回卷
    ctx: "Context"

    # 统一入口：直接暴露 target 与 wakeup 路由
    def send(self, message: "UserMessage", target: "InboxTarget",
             wakeup: bool) -> None: ...

    # 固定预设别名（下面三个）
    def followup(self, message: "UserMessage") -> None: ...   # next-turn, wakeup=True
    def steer(self, message: "UserMessage") -> None: ...      # next-step, wakeup=True
    def inject(self, message: "UserMessage") -> None: ...     # next-step, wakeup=False

    def cancel(self, cause: "AbortCause", *, keep_inbox: bool = False) -> None: ...
    async def when_idle(self) -> None: ...

AgentStatus = Literal["idle", "running"]
# 输入队列的两个槽位
InboxTarget = Literal["next-turn", "next-step"]
```

### 3.2 为什么是 `send(message, target, wakeup)` 三元组

| 参数 | 含义 | 用例 |
|---|---|---|
| `target='next-turn'` | 进"下一轮"队列 | 用户发消息 |
| `target='next-step'` | 进"下一步"队列 | 工具结果回调、steer |
| `wakeup=True` | 若无人在跑，唤醒驱动器 | 大多数情况 |
| `wakeup=False` | 不唤醒，等当前轮次自然续跑 | `inject()` 注入上下文 |

三个别名只是把这些组合固定下来。**统一成一个方法**的好处：扩展新组合（如"下一步 + 唤醒"）不需要改接口。

### 3.3 AgentHandle：disposer 是能力

```python
# 对应 dsh: AgentHandle
@dataclass
class AgentHandle:
    agent: Agent
    _dispose: Callable[[], Awaitable[None]]

    async def dispose(self) -> None:
        await self._dispose()
```

`ctx.agents.get(id)` 返回**裸 `Agent`**（无 dispose），只有创建者拿到 handle。

**为什么**：如果任何人拿到 id 就能拆除 agent，一个插件的 bug 能杀掉别人的会话。disposer 作为能力（capability）而非权限检查，更可靠。

### 3.4 Phase：三态状态机

```python
# 对应 dsh: agent-loop/src/agent.ts:48
@dataclass
class IdlePhase:
    kind: Literal["idle"] = "idle"
    last_turn: int = 0

@dataclass
class MaintenancePhase:
    kind: Literal["maintenance"] = "maintenance"
    abort: "CancelToken"
    last_turn: int = 0
    wake_requested: bool = False

@dataclass
class RunningPhase:
    kind: Literal["running"] = "running"
    abort: "CancelToken"
    turn: int = 0
    step: int = 0
    wake_requested: bool = False

Phase = IdlePhase | MaintenancePhase | RunningPhase
```

**三个要点**：

1. `status` 对外**只有 `idle | running`** —— 维护任务不算第三种状态，但它独占"真正的空闲相位"，期间不开轮次。
2. **每轮换新 `CancelToken`**：旧 token 上锁存的唤醒自动失效。
3. `wake_requested` 是**唤醒闩存**。

### 3.5 唤醒闩存（最容易被忽略的机制）

**问题**：用户可能在模型还在流式输出时又发一条消息。若直接开新轮次，会并发冲突；若丢弃，会丢消息。

**解法**：锁存，等当前轮次收尾后重放。

```python
def wake(self) -> None:
    if self.phase.kind == "running":
        self.phase.wake_requested = True     # 还不能开新轮次，先锁存
        return
    self._start_driver()
```

收敛后：

```python
async def kick(self) -> None:
    try:
        while await self.turn():
            pass
    finally:
        phase = self.phase
        self._set_phase(IdlePhase(last_turn=phase.last_turn))
        if phase.wake_requested and self.inbox.has_pending:
            self.wake()
```

**边界**：`disposed` 原因的取消**永不锁存** —— 否则拆除得等一个模型轮次才能完成。

**`.pyi` 存根**里附带事件与字段的类型；`AsyncIterator` 的 `assistant-stream` 为流式 chunk（瞬时）。

---

## 4. 一次轮次的完整时序

本模块最核心的方法。逐行对应 dsh 的 `turn()`（`agent-loop/src/agent.ts:298`）。

```
turn(turn = phase.turn + 1)
├─ session.append('turn/start', TurnStartData(turn))          ← 持久事实，先落日志
│
├─ while True:
│    step = phase.step + 1
│    decision = await pre_step(target, (turn, step))    ← agent/pre-step waterfall
│    │
│    ├─ reject                      → turn_ends = Blocked()，turn 无 step 直接关闭
│    ├─ 第一批为空（step 0）        → turn_ends = Completed()，占边界但不花模型调用  ★①
│    └─ enter(messages):
│         session.append('step/start')
│         try:
│           step_end = await self.step(decision)
│           if turn_ends is None or turn_ends.kind != 'max-tokens':
│               turn_ends = step_end                                    ★②
│         except Exception as e:
│           补记 ToolCallRecovery 收集的 pending 工具结果，否则 AggregateError  ★③
│           raise
│         finally:
│           session.append('step/end')
│
│         若 turn_ends 已定且 next-step 队列空：
│           await serial('agent/turn-stopping')       ← 自然停止的终末检查点
│         若 turn_ends 已定且队列空 → break
│         否则 target = 'next-step'，继续
│
└─ finally: session.append('turn/end', TurnEndData(turn, turn_ends))   ★④
   若还有待处理输入：换新 CancelToken、step 清零、返回 True 继续下一轮
```

### 4.1 四个 ★ 细节

**★① 空轮次不花模型调用**

```python
# 对应 dsh 原注释：
# A removed waking message or an enter decision rewritten to empty
# still owns the initial turn boundary, but it spends no model call.
if phase.step == 0 and decision.messages == []:
    turn_ends = Completed()
    return False
```

该轮次仍完整写 `turn/start` 与 `turn/end`（**日志完整性优先于节省**），但**不发模型请求**。

**★② max-tokens 粘滞**

```python
# 对应 dsh 原注释：
# max-tokens is sticky: once any step hits the ceiling, later steps
# that complete normally must not downgrade the turn outcome.
if turn_ends is None or turn_ends.kind != "max-tokens":
    turn_ends = step_end
```

假设第 1 步触顶被截断，第 2 步（由工具结果续跑）正常完成 —— 结论仍记 `max-tokens`。**"曾被截断"是用户需要知道的事实，不能被后续成功掩盖。**

**★③ 失败也要补记工具结果**

否则下一步 `derive_messages()` 会派生出"有 tool-call 无 result"的历史，直接破坏协议合法性与可重放性。

**★④ `turn/end` 写在 `finally`**

**任何退出路径都会关闭轮次**。这是日志完整性的最后一道保险。

> **Python 陷阱**：`return` 在 `try` 中执行时，`finally` 仍会执行，所以 `finally` 里要写成
> ```python
> try:
>     ...
> finally:
>     self.session.append("turn/end", TurnEndData(turn, turn_ends))
> ```
> 且注意在 `return` 之前 `turn_ends` 已赋值，否则 `finally` 里拿到 None。

---

## 5. 一次步骤的内部

```python
async def step(self, decision: EnterDecision) -> StepEndReason:
    # 1. 发起者作用域：下游可 require_initiator() 拿到本 agent
    return await self._loop_ctx.agents.with_initiator(self, self._run_step(decision))

async def _run_step(self, decision: EnterDecision) -> StepEndReason:
    # 2. 允许插件改路由
    config = await self._ctx.events.waterfall("agent/request", self._frozen_config)

    # 3. 准备调用（绑定一代 adapter）
    prepared = await self._ctx.llm.prepare_call(config, self._signal)

    # 4. 取消则都不提交
    self._signal.throw_if_aborted()
    # 逐节点 reconcile system/message
    await self._ctx.system_prompt.reconcile_system(self.session, rendered)

    # 5. 追加接纳的用户消息（仅首次尝试）
    for msg in decision.messages:
        self.session.append("user/message", UserMessageData(msg))

    # 6. 冻结请求 = derive_messages()
    messages = self.session.derive_messages()

    # 7. 流式
    assembler = BlockAssembler()
    try:
        async for chunk in prepared.stream(StreamOptions(messages=messages, tools=tools)):
            assembler.accept(chunk)
            self._dispatch.emit("agent/assistant-stream", self, chunk)
    except Exception as error:
        return await self._handle_failure(error)

    # 8. 提交 assistant/message（内嵌 stream 以保证可重放）
    msg, stream = assembler.finish()
    self.session.append("assistant/message",
                        AssistantMessageData(turn, step, msg, stream))

    # 9. 工具
    if has_tool_calls(msg):
        await run_calls(tool_calls_of(msg), self._max_parallel, self._signal)
    return Completed()
```

### 5.1 关键约束

| 约束 | 原因 |
|---|---|
| 取消发生在 4、5 之间时，**system 与 user 都不提交** | 否则会留下"用户消息进入历史但没发请求"的悬空步 |
| 重试时**不重跑 pre-step、不重加 user** | 只重新 prepare + reconcile 同一份已渲染 assembly |
| `assistant/message` 内嵌 stream | 保证可重放；否则重放时无法还原当时的推理过程 |

### 5.2 一次 attempt 一次结算

| 情形 | 记录什么 |
|---|---|
| 中断前已交付文本 | `assistant/message{interrupted: True}` |
| 中断前什么都没出 | `assistant/attempt{stream}`（只入日志，**不进模型历史**） |

`agent/assistant-stream` 的 chunk 是**瞬时的**，只有 `end` 帧的 `committed` 与持久化对应。所以进程硬中断时不会留下半个 attempt——**重放与实时 UI 不会分叉**。

---

## 6. 事件清单

| 事件 | 模式 | 语义 |
|---|---|---|
| `agent/created` | serial | 创建完成；启动前等待监听者完成 |
| `agent/disposed` | emit | 已拆除 |
| `agent/status` | emit | `idle ↔ running` 翻转（只在翻转时发） |
| `agent/inbox/inserted` | emit | 入队 |
| `agent/inbox/claimed` | emit | 被领取（带 turn 号） |
| `agent/inbox/spliced` | emit | 队列被整体替换/删除 |
| `agent/assistant-stream` | emit | 流式 chunk（瞬时，不重放） |
| `agent/pre-step` | **waterfall** | 决定这一步接纳什么：reject / enter |
| `agent/request` | **waterfall** | 改路由与参数 |
| `agent/request-error` | **waterfall** | 返回 `RetryAction(kind="retry")` 即重试 |
| `agent/turn-stopping` | **serial** | 自然停止、队列空的终末检查点 |

**只有 `session/*` 事件是持久可回放的**；所有 `agent/*` 都是进程内实时协调。

---

## 7. 取消

```python
def cancel(self, cause: AbortCause, *, keep_inbox: bool = False) -> None:
    if not keep_inbox:
        self.inbox.clear()              # 先清队列
    self.phase.abort.cancel(cause)      # 再 cancel
```

### 7.1 cause 归一化

`CancelToken.reason` 必须归一化后再进日志：

```python
AbortCause = dict   # {"kind": "user" | "parent" | "hook" | "disposed" | "interrupted"}

def aborted_cancel_cause(token: CancelToken) -> AbortCause | None:
    reason = token.reason
    if reason is None:
        return None
    if is_abort_cause(reason):
        return reason
    # 归一化外部 reason，避免把 stack 等非 JSON 塞进来
    return {"kind": "user"}
```

**为什么要归一化**：外部库会往 `reason` 上挂 `Exception` 对象，直接序列化会让日志里混入非 JSON 内容，破坏可回放性。这是"踩过的坑"，不是理论洁癖。

### 7.2 首个 cause 胜出

```python
class CancelToken:
    def __init__(self) -> None:
        self._cancelled = False
        self._reason: Any = None
        self._waiters: list[asyncio.Future] = []

    def cancel(self, reason: Any = None) -> None:
        if self._cancelled:
            return                    # 首个 cause 胜出
        self._cancelled = True
        self._reason = reason
        for f in self._waiters:
            if not f.done():
                f.set_result(None)

    @property
    def reason(self) -> Any:
        return self._reason if self._cancelled else None

    def throw_if_aborted(self) -> None:
        if self._cancelled:
            raise Cancelled(self._reason)
```

> **为什么自写 `CancelToken` 而不是直接用 `asyncio.Task.cancel()`**：`Task.cancel()` 的取消不可控（会打断任意 `await` 点），且 `CancelledError` 不能被普通 `except Exception` 捕获（继承 BaseException），导致重试、finally 逻辑容易写错。自写 token 让取消**协作式**——检查点由我们显式放置，与 dsh 的 `AbortSignal` 语义一致。

---

## 8. 作用域：每个 agent 一个隔离世界

```python
# 对应 dsh: createScope(loopCtx, this) —— 以 agent 对象本身为 key
class TurnLoop:
    def __init__(self, loop_ctx: Context) -> None:
        self.ctx = loop_ctx.scoped(self)    # self 即 ScopeKey
```

效果：

- `agent.ctx.tools.register(...)` 注册的工具**只对这个 agent 可见**；
- `agent.ctx.system_prompt.section(...)` 注册的段落**遮蔽**全局同名段落；
- agent 被 dispose 时，所有注册随作用域**逆序回卷**。

子 agent 用 `bind_scope_parent(child, parent)` 获得祖先可见性。

**"让某个会话拥有不同能力集"就是换一个 scope**，不需要复制整个 harness。

---

## 9. 多 agent：parent_agent 与深度

```python
@dataclass
class CreateAgentOptions:
    session_id: "SessionId"
    parent_agent: Agent | None = None
    meta: dict = field(default_factory=dict)   # cwd / parent_session / delegation_depth
    options: "AgentOptions" = ...
    setup: Callable[[Context, Agent], None] | None = None
```

`setup` 在 `agent/created` 之前执行，此时 scope 与 agent 都已存在但**尚未发布**。用于在建之前装配作用域环境（注册专属工具等）。

如果 `setup` 抛错或 owner dispose，**回滚事务，两个 id 都不发布**。

---

## 10. 时序

```mermaid
sequenceDiagram
  participant UI
  participant Loop as TurnLoop
  participant Sess as Session
  participant Prompt
  participant LLM
  participant Tools

  UI->>Loop: followup(msg)
  Loop->>Loop: inbox.push('next-turn'), wake()
  Loop->>Loop: status=running

  Loop->>Sess: append('turn/start')
  Loop->>Prompt: assemble + pre-step waterfall
  Prompt-->>Loop: enter([msg])
  Loop->>Sess: append('step/start')
  Loop->>LLM: prepare_call()
  Loop->>Sess: append('system/message') (若变化)
  Loop->>Sess: append('user/message')
  Loop->>Sess: derive_messages()
  Sess-->>Loop: frozen history
  LLM-->>Loop: StreamChunk*
  Loop-->>UI: agent/assistant-stream
  Loop->>Sess: append('assistant/message')
  Loop->>Tools: run_calls()
  Tools->>Sess: append('tool/call'), ('tool/result')
  Loop->>Sess: append('step/end')

  alt 还需要续跑
    Loop->>Sess: append('step/start') … 下一 step
  else 不欠工作
    Loop->>Loop: serial('agent/turn-stopping')
    Loop->>Sess: append('turn/end')
    Loop->>Loop: status=idle
  end
```

---

## 11. 错误处理

| 情形 | 行为 |
|---|---|
| `pre-step` reject | `turn/end{ blocked }`，无 step |
| 模型请求失败且不可重试 | `turn/end{ error: LlmFailure }` |
| 用户取消 | `turn/end{ aborted, reason }` |
| 工具批次失败 | 工具失败是结果；调度器故障才抛出 |
| 步骤失败但工具未写回 | 补记结果后抛 `ExceptionGroup`（Python 3.11+）或 `AggregateError` 等价物 |
| `turn/end` 写入失败 | 抛 |

**统一原则：失败结构化。** `turn/end.reason.error` 永远是 `LlmFailure`，插件不必解析自由文本。

---

## 12. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| `agent/resume` 从持久会话恢复 | 简化：只做内存内创建 |
| `maintenance` 维护任务 | 保留 Phase 三态，但**不实现具体维护任务** |
| `run_maintenance()` | 不做 |
| `when_idle()` 的完整 drain | 简化：轮询 status |
| 跨会话 fork（`seed` / `inheritedEventCount`） | 不做 |
| `agent/inbox/spliced` 的完整语义 | 简化为 inserted/claimed 两个事件 |
| `with_initiator` 的完整传播 | 简化：`contextvars.ContextVar` 单层 |
| 子 agent（subagent） | **不做**（保留 `parent_agent` 字段以说明扩展点） |

---

## 13. 验收标准

1. **基础轮次**：`followup("hi")` → 日志出现 turn/start, step/start, user, assistant, step/end, turn/end。
2. **多步轮次**：模型返回 tool-call → 同一 turn 内有第二个 step。
3. **空轮次**：`pre-step` 返回 `enter([])` → 有 turn/start 与 turn/end，**无 step/start**，无模型调用。
4. **max-tokens 粘滞**：第 1 步 finish=max-tokens，第 2 步正常 → `turn/end.reason.kind == 'max-tokens'`。
5. **取消**：中途 cancel → `turn/end.reason = aborted, kind='user'`，已交付文本记为 `interrupted`。
6. **唤醒闩存**：模型流式中再 `followup` → 不并发，当前轮次结束后自动开新轮次。
7. **disposed 不锁存**：dispose 后 `wake_requested` 不触发新轮次。
8. **作用域隔离**：agent A 注册工具，agent B 看不到。
9. **作用域回卷**：dispose agent → 其注册全部逆序撤销。
10. **契约可替换**：写一个 `MockLoop` 实现 `Agent` 协议，替换后 UI 层代码无需改动。
11. **turn/end 必写**：让 `step` 抛各种异常，断言每种情况下 `turn/end` 都在。
12. **重试不重复 user**：触发 `request-error` 重试 → 日志中 `user/message` 只有一条。

**第 6 与第 10 条最能验证是否真懂**：前者是并发正确性，后者是架构可替换性。

---

## 14. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `Agent` 接口 | `packages/core/agent/src/types.ts` |
| `AgentHandle` | `packages/core/agent/src/index.ts` |
| `Phase` 三态 | `packages/core/agent-loop/src/agent.ts:48` |
| `kick()` 主循环 | `packages/core/agent-loop/src/agent.ts:252` |
| `turn()` | `packages/core/agent-loop/src/agent.ts:298` |
| `step()` | `packages/core/agent-loop/src/agent.ts:400` |
| Inbox 投影 | `packages/core/agent-loop/src/inbox.ts` |
| 工具并发 | `packages/core/agent-loop/src/tool-calls.ts:114` |
| 作用域 | `packages/core/scope/src/index.ts` |
| 轮次生命周期图 | `docs/agent-lifecycle.md` |
