# 模块 03：会话日志（session）

- 目录：`pyagent/session/`
- 服务：`ctx.sessions`
- dsh 对应：`packages/core/session/`、`packages/session/session-persistence-jsonl/`
- **本模块是整个架构的真源**：模型看到的一切都从这里派生

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 只追加的事件日志与序号 | 事件内容怎么产生（agent/tools 管） |
| Surface 投影：日志 → 模型消息 | 消息怎么发给模型（llm 管） |
| `derive_messages()` 增量推导 | 上下文压缩策略（compaction 管，本实现暂不做） |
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

### 3.1 事件类型：Python 的判别式写法

dsh：`packages/core/session/src/types.ts:282`

Python 3.10 用 `dataclass` + `Literal` 判别字段，与 TS 的判别联合几乎一一对应：

```python
# 对应 dsh: SessionEventMap
from dataclasses import dataclass
from typing import Literal, Any

@dataclass(frozen=True)
class TurnStartData:
    turn: int

@dataclass(frozen=True)
class TurnEndData:
    turn: int
    reason: "TurnEndReason"

@dataclass(frozen=True)
class StepStartData:
    turn: int
    step: int

@dataclass(frozen=True)
class StepEndData:
    turn: int
    step: int

@dataclass(frozen=True)
class UserMessageData:
    message: "UserMessage"

@dataclass(frozen=True)
class SystemMessageData:
    turn: int
    step: int
    message: "SystemMessage"

@dataclass(frozen=True)
class AssistantMessageData:
    turn: int
    step: int
    message: "AssistantMessage"
    stream: list["AssistantStreamRecord"] | None = None

@dataclass(frozen=True)
class AssistantAttemptData:
    turn: int
    step: int
    stream: list["AssistantStreamRecord"]

@dataclass(frozen=True)
class ToolCallData:
    turn: int
    step: int
    call_id: "ToolCallId"
    name: str
    arguments: str

@dataclass(frozen=True)
class ToolResultData:
    turn: int
    step: int
    call_id: "ToolCallId"
    content: list["ContentBlock"]
    is_error: bool | None = None
```

**事件注册**（替代 TS 的声明合并）：

```python
# pyagent/session/types.py
from pyagent.kernel.events import event_registry

event_registry.register("turn/start", TurnStartData)
event_registry.register("turn/end", TurnEndData)
event_registry.register("step/start", StepStartData)
event_registry.register("step/end", StepEndData)
event_registry.register("user/message", UserMessageData)
event_registry.register("system/message", SystemMessageData)
event_registry.register("assistant/message", AssistantMessageData)
event_registry.register("assistant/attempt", AssistantAttemptData)
event_registry.register("tool/call", ToolCallData)
event_registry.register("tool/result", ToolResultData)
```

### 3.2 轮次结束原因：封闭联合

```python
# 对应 dsh: TurnEndReasonMap
@dataclass(frozen=True)
class Completed:
    kind: Literal["completed"] = "completed"

@dataclass(frozen=True)
class Blocked:
    kind: Literal["blocked"] = "blocked"

@dataclass(frozen=True)
class MaxTokens:
    kind: Literal["max-tokens"] = "max-tokens"

@dataclass(frozen=True)
class Aborted:
    kind: Literal["aborted"]
    reason: "AbortCause"

@dataclass(frozen=True)
class Errored:
    kind: Literal["error"]
    error: "LlmFailure"

TurnEndReason = Completed | Blocked | MaxTokens | Aborted | Errored
```

### 3.3 事件信封与表面意图

```python
# 对应 dsh: SessionEvent
from typing import Any

# 只有这四种事件产生模型消息
SURFACE_EVENT_TYPES = frozenset({
    "system/message", "user/message", "assistant/message", "tool/result",
})

@dataclass(frozen=True)
class SurfaceReplace:
    op: Literal["replace"]
    start_seq: int
    end_seq: int

SurfaceIntent = {"surface_op": Literal["append"] | SurfaceReplace | None}

@dataclass(frozen=True)
class SessionEvent:
    type: str               # 'turn/start' | 'user/message' | ...
    seq: "SessionSeq"
    time: float
    data: Any
    # 不认识的类型能否被跳过；缺省 = 必须拒绝
    ignorable: bool | None = None
    # 只有 surface 事件才有
    surface_op: Literal["append"] | SurfaceReplace | None = None
```

**Python 的类型系统做不到 TS 那样"编译期禁止非 surface 事件带 surfaceOp"**。替代办法：

- 构造器集中：`Session.append()` 只对 `SURFACE_EVENT_TYPES` 接受 `surface_op`；
- 测试断言：非 surface 事件带 `surface_op` → 抛 `ValueError`。

```python
def append(self, type_: str, data: Any, *,
           surface_op: SurfaceIntent | None = None) -> SessionEvent:
    if surface_op is not None and type_ not in SURFACE_EVENT_TYPES:
        raise ValueError(f"{type_} is not a surface event but carries surface_op")
    ...
```

**这是"用运行期检查替代编译期检查"的典型**——学习时注意体会代价：错误从写代码时推迟到了运行期。

---

## 4. Surface：日志到消息的投影

### 4.1 SurfaceManager 的职责

维护一组"产生了消息的事件序号"，并支持 O(1) 尾部追加 + O(n) 重建。

```python
# 对应 dsh: packages/core/session/src/surface.ts
class SurfaceManager:
    def __init__(self) -> None:
        self.nodes: list[int] = []            # 参与历史的事件序号，有序
        self.content_generation: int = 0      # 内容代数：replace 或 projection 变更时递增
        self._derived_nodes: int = 0
        self._derived_generation: int = 0
        self._derived: list[Message] = []

    def accept(self, event: SessionEvent) -> None:
        if event.type not in SURFACE_EVENT_TYPES:
            return
        op = event.surface_op
        if op is None or op == "append":
            self.nodes.append(event.seq)
        else:
            # replace：把 [start_seq, end_seq] 移除，换成当前这条
            try:
                start = self.nodes.index(op.start_seq)
                end = len(self.nodes) - 1 - self.nodes[::-1].index(op.end_seq)
            except ValueError:
                self.nodes.append(event.seq)
            else:
                if end >= start:
                    self.nodes[start:end + 1] = [event.seq]
                else:
                    self.nodes.append(event.seq)
            self.content_generation += 1
```

### 4.2 `derive_messages()` 增量算法

dsh：`packages/core/session/src/surface.ts`

```python
def derive_messages(self, log: list[SessionEvent]) -> list[Message]:
    if self.content_generation != self._derived_generation:
        # 有 replace 或投影变更 → 整表重建
        self._derived = []
        self._derived_nodes = 0
        self._derived_generation = self.content_generation
    for seq in self.nodes[self._derived_nodes:]:
        # log 是 1-based seq 的列表（seq-1 即下标）
        msg = derive_event_message(log[seq - 1])
        if msg is not None:          # 空内容（如只带 usage 的 assistant 消息）跳过
            self._derived.append(msg)
    self._derived_nodes = len(self.nodes)
    return list(self._derived)        # 新列表，元素是冻结对象
```

**三个性能要点**：
1. 纯尾部追加是 **O(新增)**，长会话每步几乎零成本。
2. 只有 `replace`（压缩）才整表重建。
3. 返回**新 dict/list 但复用 frozen 的 Message**，调用方改不动缓存。

### 4.3 空消息的边界

`assistant/message` 若只带 `usage` 而没有文本（max-tokens 触顶），派生结果是 `None`，**不进历史**。

这条规则容易被忽略：如果在历史里塞入一条空消息，某些模型 API 会直接 400。

---

## 5. 事件如何被扩展

```python
# pyagent/tools/types.py —— 工具模块往会话事件表里加类型
from pyagent.kernel.events import event_registry
event_registry.register("tool/ptc-dispatch", PtcDispatchData)
```

对应 dsh 的 `declare module '@deepseek-ai/dsh-session/types'`。

**为什么不用字符串键的字典**：因为注册表能让 `append("tool/ptc-dispatch", data)` 在测试层面有类型校验——`data` 的字段名写错会被测试发现（而非编译期）。

---

## 6. `ignorable`：兼容性方向

```python
# 不认识的事件类型，读者能否跳过
ignorable: bool | None = None
```

规则：**不认识的类型若无此标记，读者必须拒绝重建会话。**

方向很关键：

| 默认值 | 忘标 marker 的后果 |
|---|---|
| 可忽略（错） | 静默续一个残缺会话 → 模型看到错误历史 |
| **不可忽略（对）** | 多拒绝一次，用户重开即可 |

**宁可过度拒绝，不可静默丢弃。**

```python
def assert_readable(event: dict) -> None:
    if not event_registry.is_known(event.get("type")) and not event.get("ignorable"):
        raise SessionFormatError(
            f'unknown event type "{event.get("type")}" at seq {event.get("seq")}; '
            "it is not marked ignorable, so this session cannot be rebuilt safely"
        )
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

```python
# 对应 dsh: encodeSegment()
import re

def encode_segment(raw: str) -> str:
    if raw in ("", ".", "..") or math.isnan(...):
        raise ValueError("invalid session id")
    return re.sub(r'[\/\\:*?"<>|\x00-\x1f]', lambda m: f"%{ord(m.group(0)):02x}", raw)
```

**为什么必须转义**：`../` 会导致写到其它目录，`NUL` 会截断路径。这是最常见的安全漏洞来源之一。

### 7.2 写入策略

| 方面 | 做法 | 为什么 |
|---|---|---|
| 惰性创建 | `create()` 不写盘；首个 `append` 才写 | 避免空会话产生垃圾目录 |
| 单写者 | 文件锁 + 进程内单写者 | 两个进程同时写会交错损坏 |
| 每批 flush | 一次 append 批次后 `flush` + `fsync` | 崩溃时最多丢最后一批 |
| 失败回滚 | 写失败则 `truncate` 回先前长度 | 不让半个批次留下 |
| 不可变 | **已提交事件永不重写** | 重写即破坏了"日志是事实"的前提 |

```python
import json, os

class JsonlPersistence:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._handle: IO[str] | None = None
        self._queue: asyncio.Queue[SessionEvent] = asyncio.Queue()
        self._worker: asyncio.Task | None = None

    async def enqueue(self, event: SessionEvent) -> None:
        await self._queue.put(event)

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            await self._write_one(event)

    async def _write_one(self, event: SessionEvent) -> None:
        if self._handle is None:
            await self._open_and_claim()
        h = self._handle
        before = h.tell()
        try:
            h.write(json.dumps(event_to_dict(event), ensure_ascii=False) + "\n")
            h.flush()
            os.fsync(h.fileno())
        except Exception:
            h.seek(before)
            h.truncate()
            raise
```

### 7.3 崩溃恢复

```
读取时：
1. 逐行读取，json.loads 失败 → 撕裂的末尾行 → 丢弃该行及其后所有内容
2. 检查最后一条事件：
   - 是 turn/start 但没有对应 turn/end → 补一条合成 turn/end
     reason: {"kind": "aborted", "reason": {"kind": "interrupted"}}
   - 是 tool/call 但没有 tool/result → 补一条合成 tool/result
     isError: True, content: [text("tool outcome unknown after interruption")]
3. 检查每条 assistant/message 是否有对应结束
```

dsh：`packages/core/session/src/repair.ts` 的 `openTurnClosers()`

**补 closer 为什么必要**：否则恢复后的日志"有 call 无 result"，下一步 `derive_messages()` 会派生出协议非法历史——模型可能直接报错。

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
  Surf->>Surf: nodes.append(seq=2)
  Sess->>Sub: emit('session/event')

  Note over Agent: 准备请求
  Agent->>Sess: derive_messages()
  Sess->>Surf: derive_messages(log)
  Surf-->>Agent: [userMsg]  ← 只有 1 条，turn/start 不产生消息

  Agent->>Sess: append('assistant/message', {msg, stream})
  Sess->>Surf: accept → nodes.append(seq=3)
  Agent->>Sess: derive_messages()
  Surf-->>Agent: [userMsg, assistantMsg]
```

---

## 9. 错误类型

```python
class SessionFormatError(Exception): ...       # 格式不可读
class SessionLockedError(Exception): ...       # 并发写
class SessionCorruptedError(Exception): ...    # 校验失败
```

**三种错误必须区分**：可读但被锁（`Locked`）、完全无法理解（`Format`）、能读但有损坏（`Corrupted`）。恢复策略完全不同。

---

## 10. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| 代际共存 v0…v4 + 逐级迁移链 | 单一 `v1`，无迁移 |
| zstd 多帧压缩 | 纯文本 JSONL（不压缩，便于学习时直接看） |
| 投影 seam（`ctx.sessionProjections`） | **不做**（本实现 UI 直接消费原始事件） |
| `SessionMessageProjection` | 不做 |
| 文件锁（flock） | 进程内单写者 + 启动时检查锁文件存在性 |

---

## 11. 验收标准

1. **追加与推导**：写 `user/message` + `assistant/message`，`derive_messages()` 返回 2 条。
2. **非 surface 事件不产生消息**：`turn/start`、`step/start`、`tool/call` 都不进历史。
3. **空消息跳过**：`assistant/message` 只有 usage → 派生 `None` → 不进历史。
4. **replace**：追加 5 条消息，再追加一条带 `SurfaceReplace(2,5)` 的 → 推导出 3 条（第 1 条 + 替换条）。
5. **增量正确性**：连续推导 3 次，结果一致；只在有新节点时变化。
6. **`ignorable` 拒绝**：读取未知类型且无 marker → 抛 `SessionFormatError`。
7. **崩溃恢复**：手工制造"有 turn/start 无 turn/end"的文件 → 打开后补出合成 `turn/end`。
8. **路径安全**：SessionId 为 `"../evil"` 时 `encode_segment` 产生安全路径。
9. **回归自检（测试版）**：写 100 条随机事件 → 关闭 → 重开 → 第二次推导与第一次**逐字节相同**。

**第 9 条是理解"事件溯源"的最强证据** —— 它证明"状态 = 事件序列的函数"。

---

## 12. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `SessionEventMap` | `packages/core/session/src/types.ts:282` |
| `SessionEvent` 判别联合 | `packages/core/session/src/types.ts` |
| `SESSION_FORMAT_VERSION` | `packages/core/session/src/types.ts:90` |
| Surface 与 `derive_messages` | `packages/core/session/src/surface.ts` |
| 崩溃修复 | `packages/core/session/src/repair.ts` |
| JSONL 持久化 | `packages/session/session-persistence-jsonl/` |
| 投影 seam | `packages/session/session-projection/src/index.ts` |
