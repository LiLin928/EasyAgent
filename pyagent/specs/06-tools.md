# 模块 06：工具（tools）

- 目录：`pyagent/tools/`
- 服务：`ctx.tools`
- dsh 对应：`packages/core/tools/`
- **本模块是流水线最复杂的地方**：八段式执行 + 双层策略

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 工具注册与作用域可见性 | 工具具体实现（各 tool-* 包管） |
| 给模型的 schema 生成 | schema 该描述什么 |
| 执行流水线（八段） | 审批怎么问人（approval 管） |
| 并发分类与按序提交 | 进程怎么起（sandbox/subprocess 管） |
| 结果规范化与冻结 | 结果该怎么展示（presentation 管） |

一句话：**管理"模型能看见哪些工具"以及"一次调用要过哪些关"。**

---

## 2. 两个半边

| 半边 | 解决 |
|---|---|
| **注册表** | 某个 agent 能看见哪些工具 |
| **流水线** | 一次调用经过哪些关卡、谁能改写、谁只能否 |

这两件事必须分开，因为它们的生命周期不同：注册表随插件装载变化，流水线在每次调用时执行。

---

## 3. 数据结构

### 3.1 ToolDefinition

```python
# 对应 dsh: packages/core/tools ToolDefinition
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

@dataclass
class ToolOutputDefinition:
    schema: dict[str, Any]
    render: Callable[[Any, Any], list[ContentBlock]]

@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]            # JSON Schema（由 pydantic 转出）
    output: ToolOutputDefinition

    execute: Callable[[Any, "ToolRunContext"], Awaitable[Any]]

    # post-execute 之前安装已准备内容
    project_content: Callable[["ToolRunContext", Any], list[ContentBlock] | None] | None = None
    # 最后一次纯内容不变量；必须纯、不抛
    finalize_content: Callable[["ToolRunContext", Any], list[ContentBlock] | None] | None = None

    # 超时；永不下发模型
    timeout_ms: int | None = None
    # 只有严格返回 True 才并行；抛错/缺省 = 独占
    is_concurrency_safe: Callable[[Any], bool] | None = None

    # 纯函数：流式与重放都能调
    present_call: Callable[[Any], "ToolCallView"] | None = None
    present_result: Callable[[Any, Any], "ToolResultView"] | None = None
```

### 3.2 逐字段设计意图

| 字段 | 意图 |
|---|---|
| `output` **强制** | 工具不能说"返回任意东西"。输出 schema 是契约的一部分 |
| `execute` 只返回规范 JSON | 副作用与结果表达分离；结果必须可序列化 |
| `timeout_ms` 永不下发 | **计时与终止分离**：模型不该知道超时值，否则会针对性绕过 |
| `is_concurrency_safe` 缺省 = 独占 | **失败方向正确**：不确定就不并发 |
| `project_content` 在 post 之前 | 允许工具在策略审查前就确定可见内容 |
| `finalize_content` 必须纯 | 它是最后一道关，若抛错会导致结果无法交付 |
| `present_call`/`present_result` 纯函数 | UI 可重放：流式时调一次、重放时再调一次，结果一致 |

### 3.3 ToolRunContext

```python
@dataclass
class ToolRunContext:
    call_id: "ToolCallId"
    # 不透明品牌 token：调用者无法伪造执行身份
    token: "ToolExecutionToken"
    agent: "Agent"
    signal: "CancelToken"
    # 记录工具自有事件
    append: Callable[[str, Any], None]
```

---

## 4. 作用域化可见集

```python
# 对应 dsh: ScopedLayers.chainLayers
class ToolRegistry:
    def __init__(self) -> None:
        self._global: dict[str, ToolEntry] = {}
        self._scoped: WeakKeyDictionary[ScopeKey, dict[str, ToolEntry]] = WeakKeyDictionary()
        self._layers: dict[ScopeKey, ToolLayer] = {}

    def visible(self, scope: ScopeKey | None = None) -> dict[str, ToolEntry]:
        result = dict(self._global)
        for layer in self._chain_layers(scope):      # 近祖遮远祖
            for name, entry in layer.entries.items():
                result[name] = entry
        return apply_restrictions(result, self._chain_layers(scope))
```

### 4.1 逐层继承，近祖遮远祖

```
global:  { bash, read, write, search }
agent A: { read: readOnlyVersion }     ← 遮蔽 global 的 read
sub-A  : 无自己的层 → 继承 A（读到 readOnlyVersion）
```

子 agent 能看见祖先层。这符合直觉：子 agent 应继承父能力。

### 4.2 `restrict()` 的关键细节

```python
def restrict(self, *, allow: list[str] | None = None,
             deny: list[str] | None = None) -> Disposable:
    if self._scope is None:
        raise ValueError("restrict requires a scoped context")
    if not allow and not deny:
        raise ValueError("empty filter")
    # 只过滤"继承面"，不剥离本层注册
    def execute():
        add_restriction(self._scope, Restriction(allow=allow, deny=deny))
        return lambda: remove_restriction(self._scope, ...)
    return self.ctx.effect(execute, "tools.restrict")
```

**为什么不能剥离本层注册**：如果 restrict 连本层都过滤，子 agent 给自己注册的结构化输出工具会被**自己的**能力过滤器干掉。这个 bug 很隐蔽——表现为"子 agent 突然无法输出结构化结果"，而原因在别处。

### 4.3 多个 restriction 取交集

```python
def apply_restrictions(visible, chains):
    for layer in chains:
        for f in layer.restrictions:
            for name in list(visible):
                if f.deny and name in f.deny:
                    visible.pop(name, None)
                elif f.allow is not None and name not in f.allow:
                    visible.pop(name, None)
    return visible
```

**被过滤掉的工具"既不出现在提示词中，也拒绝执行"** —— 与不存在无法区分（对应 dsh 原话）。

---

## 5. 执行流水线（八段）

这是本模块的核心。顺序即语义，不可调换。

```
┌─ 1. 分类 ──────────────────────────────────────────┐
│   ctx.tools.execution_mode(exec) → 'parallel' | 'exclusive'
└────────────────────────────────────────────────────┘
┌─ 2. 记录 tool/call（先记录，再执行）──────────────────┐
│   失败时才有可引用的 call_seq                       │
└────────────────────────────────────────────────────┘
┌─ 3. tools/pre-execute（waterfall）───────────────────┐
│   返回 allow | deny | cancel | ask                   │
│   ask → ctx.approval 一次性审批                     │
│        （缺失/取消/拒绝/抛错 → 一律 deny）          │
└────────────────────────────────────────────────────┘
┌─ 4. 单调守卫（guards）──────────────────────────────┐
│   只能 deny 或弃权；不能推翻 deny；顺序不可重排     │
└────────────────────────────────────────────────────┘
┌─ 5. tools/execute（around）─────────────────────────┐
│   超时 / 重试 / 指标                                 │
│   只能换 exec.signal，注册表会重新融合原 signal      │
└────────────────────────────────────────────────────┘
┌─ 6. 工具体 execute() ───────────────────────────────┐
│   fs 写改走 fs/write-intent / fs/edit-intent        │
└────────────────────────────────────────────────────┘
┌─ 7. project_content → tools/post-execute ───────────┐
│   accept | block + additionalContexts               │
└────────────────────────────────────────────────────┘
┌─ 8. 规范化 → finalize_content → tools/result ───────┐
│   异常 → isError；结果冻结为无损 JSON               │
└────────────────────────────────────────────────────┘
```

### 5.1 为什么"先记录 call 再执行"

```python
call_seq = session.append("tool/call", ToolCallData(
    turn=turn, step=step, call_id=call_id, name=name, arguments=arguments))
# 然后才执行
result = await execute(...)
```

如果执行后再记录，一旦执行中崩溃，日志里就有 result 没 call——非法。先记录保证：**要么有 call 没 result（可补合成），要么两者都有**。

### 5.2 waterfall 与单调守卫的分工

| 层 | 能力 | 用途 |
|---|---|---|
| `tools/pre-execute` waterfall | allow / deny / cancel / ask，可读上下文 | "看情况决定"的策略：hook、权限、沙箱模式 |
| 单调 guards | **只能 deny 或弃权**，顺序不可重排 | 必须生效的安全底线 |

**第二层不能推翻第一层的 deny**，只能继续 deny。**顺序不可重排**意味着后注册的安全守卫不会被前面的"允许"挤掉。

```python
# 守卫只有两种返回
@dataclass
class GuardDeny:
    kind: Literal["deny"] = "deny"
    reason: str = ""

@dataclass
class GuardAbstain:
    kind: Literal["abstain"] = "abstain"

GuardResult = GuardDeny | GuardAbstain

for guard in self._guards_in_order():      # global 先，scope 链后
    r = await guard(exec)
    if r.kind == "deny":
        return deny(r.reason)              # 直接终局，后续守卫不看
```

### 5.3 `cancel` 与 `deny` 为什么分开

| 值 | 语义 | 模型看到 |
|---|---|---|
| `deny` | 策略不允许 | "被拒绝" |
| `cancel` | 调用方主动撤回 | "被取消" |

混在一起时，模型无法区分，会做出错误后续（如换个写法重试一个本不该做的操作）。

### 5.4 为什么排除"参数改写"

流水线**不允许**改写工具参数。原因：**参数已经记录并展示给用户了**。

如果中途能改写，模型看到的是 A、实际执行的是 B —— 直接破坏"模型可见 ⟺ 已记录"。

这是 dsh 里一条容易觉得"不方便"、但极其重要的约束。

### 5.5 `tools/execute` 的 signal 约束

```python
async def on_execute(exec_, next):
    # 中间件可以换 signal（如加超时）
    timeout = CancelToken()
    merged = merge_signals(exec_.signal, timeout)
    try:
        return await next(exec_.with_signal(merged))
    finally:
        timeout.cancel()
```

约定：中间件**可以**换 `exec.signal`，但注册表在下一层会**重新融合**原调用者的 signal。

**目的**：中间件无法切断用户取消。如果中间件把 signal 换成自己的，用户按 Ctrl+C 就停不下来——这是一个常见且危险的 bug。

---

## 6. 并发：分类 → 滚动池 → 按序提交

```python
# 对应 dsh: packages/core/agent-loop/src/tool-calls.ts:114
async def run_calls(calls: list[PlannedCall], max_parallel: int,
                    signal: CancelToken) -> GroupOutcome:
    slots: list[Slot | None] = [None] * len(calls)
    committed = 0

    # 只在连续槽位就绪时推进
    async def commit_ready() -> None:
        nonlocal committed
        while committed < len(calls):
            slot = slots[committed]
            if slot is None:               # 前面还没完成
                break
            result = finalize(slot)
            append_tool_result(session, calls[committed].block, result)
            committed += 1

    async def start_call(index: int) -> None:
        # 每次启动前重新分类（注册表可能已变）
        mode = await ctx.tools.execution_mode(calls[index].exec)
        if mode == "exclusive" and in_flight:
            await drain(in_flight)         # barrier：等滚动池排空
        append_tool_call(session, calls[index].block)
        # ... 执行
```

### 6.1 三个机制

1. **分类**：`exclusive` 单独成 barrier，`parallel` 进有界滚动池。
2. **重新分类**：`start_call` 前**再读一次**——注册表可能在调度过程中变了。
3. **按序提交**：dispatch 可重叠，但结果**严格按模型顺序**写入日志。

```
模型产出：[A, B, C]
执行：A、B 并行启动，C 等 A 完成
B 先完成 → 不提交（committed 卡在 A）
A 完成 → 提交 A、B 连续两条 → committed 推进到 2
C 完成 → 提交 C
日志顺序：call A, result A, call B, result B, call C, result C
```

**为什么必须按序**：
- 日志可回放、可读；
- 工具结果与它的 call 相邻（模型不用跳着找）；
- 某些模型 API 要求 tool result 必须紧跟 tool call。

### 6.2 abort 时的处理

```python
# 为未启动的 call 补记合成错误结果
for call in calls[started:]:
    append_tool_result(session, call.block, synth_error("not started: cancelled"))
```

否则会留下"有 call 无 result"的非法历史。

---

## 7. `additionalContexts`：结果的副作用注入

```python
# tools/post-execute 返回
@dataclass
class PostExecuteResult:
    kind: Literal["accept", "block"] = "accept"
    additional_contexts: list[UserMessage] = field(default_factory=list)
```

这些上下文在**整个工具批次结束后**按 FIFO 注入为 `user/message`。

**为什么不在单个工具完成后立即注入**：会打断"call…result"的相邻性。等批次结束再注入，保持 call/result 配对完整。

---

## 8. 时序

```mermaid
sequenceDiagram
  participant Agent
  participant Tools as ToolRegistry
  participant Pre as pre-execute
  participant Apr as approval
  participant G as guards
  participant Exec as execute
  participant Body as 工具体
  participant Sess as Session

  Agent->>Tools: run_calls([A,B])
  Tools->>Sess: append('tool/call' A)
  Tools->>Pre: waterfall
  alt 返回 ask
    Pre->>Apr: request()
    Apr-->>Pre: allowed-once | rejected | unavailable
  end
  Pre-->>Tools: allow
  Tools->>G: 单调守卫
  G-->>Tools: abstain
  Tools->>Exec: around
  Exec->>Body: execute()
  Body-->>Exec: result
  Exec-->>Tools: result
  Tools->>Tools: project_content
  Tools->>Tools: post-execute
  Tools->>Tools: finalize_content
  Tools->>Sess: append('tool/result' A, 冻结 JSON)
```

---

## 9. 错误处理

| 情形 | 行为 |
|---|---|
| `pre-execute` 抛错 | 规范化为 `isError` 结果 |
| 审批无应答者 | `deny`（fail-closed） |
| 守卫抛错 | 视为 `deny`（保守） |
| 工具体抛错 | 规范化为 `isError` 结果，不向上抛 |
| `finalize_content` 抛错 | 记录但因"必须纯"而应视为 bug，测试要断言它从不抛 |
| 批次被 abort | 未启动的 call 补合成错误结果 |
| 调度器故障 | 排空在途调用，为其余补结果，向上抛 |

**统一原则：工具失败是"结果"，不是"异常"。** 唯一例外是调度器本身的故障（那是系统问题，不是工具问题）。

---

## 10. 内置工具

本实现提供五个工具，用来验证流水线各段：

| 工具 | 验证哪一段 |
|---|---|
| `read_file` | 基础执行、`project_content` |
| `write_file` | `fs/write-intent`、先读后改 |
| `bash` | 沙箱、审批、`is_concurrency_safe=False` |
| `glob` | `parallel` 并发安全 |
| `grep` | 结果截断、`additionalContexts` |

---

## 11. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| PTC 模式（`run_code` 折叠） | 不做 |
| `deferLoading`（延迟 schema） | 不做 |
| `ToolExecutionToken` 的完整品牌传递 | 简化：用 symbol 作为 token |
| `tools/result` 的无损 JSON 快照 | 简化为 `copy.deepcopy` |
| 工具展示层（`present_call` 的完整 View 类型） | 简化：返回 `{title, status}` |
| `defer_context` / `conclude_turn` | 不做 |
| MCP 工具适配 | 不做 |

---

## 12. 验收标准

1. **注册与可见**：注册工具后 `schemas()` 能取到。
2. **遮蔽**：scoped 注册同名工具 → 该 scope 内只看到 scoped 版。
3. **restrict 不剥离本层**：scoped 层先 `restrict(deny=['x'])` 再注册 `x` → `x` 仍可见。
4. **restrict 拒绝执行**：被过滤的工具即使被强行调用也拒绝，错误与"不存在"一致。
5. **八段顺序**：埋点记录每段调用顺序，断言严格为 1→8。
6. **审批 fail-closed**：不挂 approval 服务时 `ask` → deny。
7. **守卫只能 deny**：`pre-execute` 返回 allow 后，守卫仍可 deny；守卫不能把 deny 改回 allow。
8. **按序提交**：让第二个调用先完成，断言日志顺序仍为 call1,result1,call2,result2。
9. **并发安全缺省独占**：`is_concurrency_safe` 抛错 → 该调用串行。
10. **参数不可改写**：断言 `tool/call` 记录的 arguments 与执行收到的完全一致。
11. **abort 补结果**：中途取消，未启动的 call 有合成 result。
12. **工具失败不抛**：工具体抛错时，`run_calls` 正常返回，result 为 `isError`。

**第 8 条是这个模块最值得亲自跑一遍验证的**——把日志打印出来，肉眼看到乱序完成、顺序提交。

---

## 13. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `ToolDefinition` | `packages/core/tools/src/index.ts` |
| 执行流水线 | `docs/tool-execution-pipeline.md` |
| 作用域可见集 | `packages/core/scope/src/` |
| 并发调度 | `packages/core/agent-loop/src/tool-calls.ts:114` |
| schema DSL | `packages/core/tools/src/schema.ts` |
