# 模块 01：内核（kernel）

- 目录：`pyagent/kernel/`
- 服务：无（基础设施，所有模块依赖它）
- **本模块是整个项目的学习重点**：一切皆插件的全部语义都在这里
- dsh 对应：`vendor/cordis/src/`（context.ts / service.ts / fiber.ts / events.ts / registry.ts）

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 服务注册与解析 | 服务具体做什么（业务模块管） |
| 插件生命周期（加载/卸载/重载） | 插件业务逻辑 |
| 副作用的注册与逆序回滚 | 副作用内容 |
| 事件的五种派发语义 | 事件谁来监听 |
| 插件依赖的持续跟踪 | 依赖怎么用 |

一句话：**内核只提供"可组合、可撤销、可替换"的运行时，不提供任何业务能力。**

---

## 2. 文件结构

```
pyagent/kernel/
├── __init__.py
├── context.py      Context 类（服务容器）
├── service.py      Service 抽象基类
├── fiber.py        Fiber（插件实例）+ effect 栈
├── events.py       事件派发（五种模式）+ EventRegistry
├── registry.py     插件注册表 + Plugin 类型三形态
├── scope.py        Scope（作用域）
├── errors.py       错误类型
├── types.py        Protocol 定义（Plugin / Disposable / Effect）
└── context.pyi     给类型检查器的存根（声明 ctx.<service> 的返回类型）
```

---

## 3. 数据结构

### 3.1 Plugin 三形态

dsh：`vendor/cordis/src/registry.ts:120-133`

```python
from typing import Protocol, AsyncIterator, Awaitable, Callable, Any
from dataclasses import dataclass

class PluginMetadata(Protocol):
    name: str
    Config: type[BaseModel] | None      # pydantic 模型
    inject: tuple[str, ...]              # 依赖服务名
    provide: tuple[str, ...]             # 提供的服务

# 三形态（Python 中统一用 Protocol 描述）
class PluginCallable(Protocol):
    name: str
    Config: type[BaseModel] | None
    inject: tuple[str, ...]
    def __call__(self, ctx: "Context", config: Any) -> Awaitable[None] | None: ...

class PluginObject(Protocol):
    name: str
    Config: type[BaseModel] | None
    inject: tuple[str, ...]
    def apply(self, ctx: "Context", config: Any) -> Awaitable[None] | None: ...
```

**三种都支持**：

```python
# 形态一：函数
def my_plugin(ctx, config): ...

# 形态二：类（实例化即 apply）
class MyPlugin:
    name = "my"
    inject = ("tools",)
    def __init__(self, ctx, config): ...

# 形态三：对象式（最常见，因为 inject 与 Config 是静态元数据）
class ToolsPlugin:
    name = "tools"
    inject = ()
    Config = ToolsConfig           # pydantic BaseModel
    def apply(self, ctx, config): ...
```

**为什么三形态都要**：函数最简洁；类适合携带状态；对象式方便写 `inject` 元数据与 `Config` 校验器。实际用得最多的是对象式。

### 3.2 Effect / Disposable

```python
# 对应 dsh: vendor/cordis/src/fiber.ts:74-95
Disposable = Callable[[], "Awaitable[None] | None"]

# 四种形态：
# 1. 同步 disposer:      lambda: None
# 2. 异步 disposer:      async def dispose(): ...
# 3. 生成器（同步）:       def gen(): yield dispose1; yield dispose2
# 4. 异步生成器:          async def agen(): yield dispose1
Effect = (
    Disposable
    | "Iterable[Disposable]"
    | "Awaitable[Disposable]"
    | "AsyncIterable[Disposable]"
)
```

**生成器形态的意义**：`ctx.effect()` 可以被写成 `function*` 或 `async def` 生成器，边产出边注册。对"注册一批工具"很自然：

```python
def register_all(ctx):
    def gen():
        for tool in tools:
            yield ctx.tools.register(tool)
    ctx.effect(gen, "register tools")
```

且如果生成过程中途抛错，**已产出的 disposer 仍在栈上**，会被正确回滚——"部分成功也要清理"。

### 3.3 Fiber 六态

```python
# 对应 dsh: vendor/cordis/src/fiber.ts:147
from enum import Enum

class FiberState(str, Enum):
    PENDING = "pending"      # 已声明但依赖未满足
    LOADING = "loading"      # apply() 执行中
    ACTIVE = "active"        # 已加载，服务可用
    FAILED = "failed"        # apply() 抛出或配置非法
    UNLOADING = "unloading"  # 正在执行 disposer 链
    DISPOSED = "disposed"    # 完全卸载
```

**六态为什么不是四态**：`UNLOADING` 与 `DISPOSED` 分开是必要的——正在卸载时不得再注册新 effect（会立即抛 `INACTIVE_EFFECT`），但 disposer 还在跑，某些清理逻辑需要知道自己处于卸载中。

### 3.4 Scope

```python
# 对应 dsh: packages/core/scope 的 ScopeKey
ScopeKey = object   # 不透明，按引用比较

@dataclass
class Scope:
    ctx: "Context"
    async def dispose(self) -> None: ...
```

**唯一语义**：某项注册要么是全局的（`key is None`），要么属于恰好一个 scope。**只有两层，不做多级继承**（继承靠 `bind_scope_parent` 的父子绑定实现）。

---

## 4. Context：服务容器

dsh 用 Proxy 拦截属性访问触发服务解析。本实现用**显式解析**，已在总纲 §3 说明原因。同时提供 `__getattr__` 与 `__getitem__` 双通道，并附 `.pyi` 存根。

### 4.1 接口

```python
# 对应 dsh: context.ts:71（Proxy 版）；本实现改为显式解析 + 双通道
class Context:
    fiber: Fiber
    events: EventsService
    registry: RegistryService

    def extend(self, meta: dict | None = None) -> "Context": ...
    def scoped(self, key: ScopeKey) -> "Context": ...

    def __getitem__(self, name: str) -> Any:
        return self._resolve(name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return self._resolve(name)

    def resolve(self, name: str) -> Any:
        """解析服务；缺失抛 ServiceNotFoundError；提供者未满足抛 ServiceUnavailableError"""
    def try_resolve(self, name: str) -> Any | None: ...

    def effect(self, body: Effect, label: str = "anonymous") -> Disposable: ...
    def plugin(self, p: Plugin, config: Any = None) -> Fiber: ...
    def inject(self, deps: tuple[str, ...],
               callback: Callable[["Context"], Awaitable[None] | None]) -> Fiber: ...
    def on(self, name: str, listener: Callable, *, prepend: bool = False) -> Disposable: ...
    def provide(self, name: str, value: Any) -> Disposable: ...

    def emit(self, name: str, *args: Any) -> None: ...
    async def parallel(self, name: str, *args: Any) -> None: ...
    async def serial(self, name: str, *args: Any) -> Any: ...
    async def bail(self, name: str, *args: Any) -> Any: ...
    async def waterfall(self, name: str, *args: Any) -> Any: ...
```

### 4.2 服务解析算法

```
resolve(name):
  1. 从当前 Context 沿归属链向上找 _services 是否含 name
  2. 找到则返回
  3. 未找到 → 检查全局 Registry 是否有"已注册但依赖未满足"的提供者
     - 有 → 抛 ServiceUnavailableError（附带谁在等它）
     - 无 → 抛 ServiceNotFoundError
```

**为什么要区分两种错误**：dsh 里"提供者存在但依赖未满足"是**合法等待状态**，不是错误。诊断时看 `fiber.state == PENDING` 就知道；而"根本没人提供"才是真错误。这个区分解释了为什么 `cordis.yaml` 行序无关。

### 4.3 服务生命周期绑定

```python
# 对应 dsh: service.ts:42 Service 构造即 provide
def provide(self, name: str, value: Any) -> Disposable:
    def execute():
        self._services[name] = value
        def dispose():
            self._services.pop(name, None)   # disposer 即注销
        return dispose
    return self.effect(execute, f"provide({name})")
```

**注册本身就是一条 effect** —— 提供者的 fiber 卸载时，服务自动消失。这是 dsh 里最关键的一句话。

---

## 5. Service 基类

```python
# 对应 dsh: service.ts:11
class Service:
    def __init__(self, ctx: Context, name: str) -> None:
        self.ctx = ctx
        self.name = name
        # 构造即注册；随 fiber 卸载自动注销
        ctx.provide(name, self)
```

使用方式：

```python
class ToolsService(Service):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx, "tools")

    def register(self, definition: ToolDefinition) -> Disposable: ...

# 插件里
ctx.plugin({
    "name": "tools",
    "inject": [],
    "apply": lambda ctx: ToolsService(ctx),
})
```

**为什么用类而不是 Protocol**：因为"注册"这个动作必须发生在构造里，Protocol 无法承载。这也是 dsh 词汇表明确要求的——Service Definition 必须是 Service 子类或具体注册表，**绝不是 TypeScript interface / Python Protocol**。

---

## 6. Fiber：插件实例

### 6.1 核心状态

```python
# 对应 dsh: fiber.ts
class Fiber:
    state: FiberState = FiberState.PENDING
    disposables: list[Disposable] = []       # effect 栈
    _effects_meta: list[EffectMeta] = []     # 诊断用
```

### 6.2 加载流程

```
plugin(p, config):
  1. 校验 config（p.Config.model_validate）→ 非法则 FAILED，抛 ValidationError
  2. 检查 inject 依赖：全部 resolve 得通？
     - 否 → PENDING，注册到"等待依赖"表，返回
     - 是 → 继续
  3. LOADING
  4. 规范化 p 为 apply(ctx, config) 并调用
     - 抛错 → FAILED，回滚已注册的 effect
     - 成功 → ACTIVE
```

### 6.3 卸载流程（最需要理解的部分）

```python
# 对应 dsh: fiber.ts:675 _unload
async def unload(self) -> None:
    if self.state in (FiberState.UNLOADING, FiberState.DISPOSED):
        return
    self.state = FiberState.UNLOADING
    # 逆序执行 —— 后注册的先撤销
    for dispose in reversed(list(self.disposables)):
        result = dispose()
        if inspect.isawaitable(result):
            await result
    self.disposables.clear()
    self.state = FiberState.DISPOSED
    self.ctx.registry.notify_unloaded(self)
```

**逆序为什么重要**：假设插件先注册了 `tools` 服务，又从 `approval` 取了引用。卸载时若正序，会先注销 `tools`，但此时还有代码在用它；逆序则先撤销上层依赖，再撤销基础服务。这与资源获取顺序相反，符合常识。

### 6.4 effect 栈

```python
# 对应 dsh: fiber.ts:418
def effect(self, body: Effect, label: str = "anonymous") -> Disposable:
    if self.state == FiberState.UNLOADING:
        raise CordisError("INACTIVE_EFFECT", "cannot register an effect while unloading")

    def push(d: Disposable) -> None:
        self.disposables.append(d)
        self._effects_meta.append(EffectMeta(label=label, children=[]))

    if callable(body):
        push(body)
    elif hasattr(body, "__aiter__"):               # 异步生成器：边产出边注册
        async def consume():
            async for d in body:
                push(d)
        # 同步函数内无法 await —— 见下方说明
    elif hasattr(body, "__iter__"):                 # 同步生成器：立即全部注册
        for d in body:
            push(d)
    else:                                            # awaitable disposer
        async def consume():
            push(await body)
        # 同上

    return lambda: None   # 实际返回的是"该 effect 自己的撤销入口"，见实现细节
```

> **Python 特有难点**：`ctx.effect()` 在 TS 中可 `await`，在 Python 中若既想支持同步调用（`ctx.effect(gen)`）又要等待异步生成器，需要区分两个入口。**设计决定**：提供 `effect()`（同步函数/同步生成器/可调用 disposer）与 `aeffect()`（异步，`async def` / 异步生成器 / awaitable）两个方法。文档中统一写作 `ctx.effect()`，实现时按同步/异步分派。

**生成器形态的意义**：同步生成器在 `effect()` 内立即注册全部；异步生成器在 `aeffect()` 内 `async for` 注册，**中途抛错时已产出的 disposer 仍在栈上**，会被正确回滚。

---

## 7. 事件系统

### 7.1 EventRegistry：声明合并的 Python 替代

dsh 用 `declare module './events.ts' { interface EventMap { ... } }` 做声明合并。Python 没有这个机制，改用**运行期注册表**：

```python
# pyagent/kernel/events.py
class EventRegistry:
    def __init__(self) -> None:
        self._types: dict[str, type[Any]] = {}

    def register(self, name: str, payload: type[Any] | None = None) -> None:
        self._types[name] = payload

    def payload_type(self, name: str) -> type[Any] | None:
        return self._types.get(name)
```

各模块在 import 时注册自己关心的事件：

```python
# pyagent/session/types.py
registry.register("session/event", SessionEvent)
registry.register("agent/status", AgentStatusEvent)
```

**代价**：失去编译期穷尽检查（写错事件名要到运行期才发现）。**缓解**：测试中校验"所有已知事件名都在注册表内"，且 `on()` 对未知事件名发出 warning。

### 7.2 五种派发模式

dsh：`vendor/cordis/src/events.ts:32`

| 模式 | 语义 | 何时用 |
|---|---|---|
| `emit` | 同步调用所有监听者，不等待，返回值忽略 | 纯通知，如 `agent/status` |
| `parallel` | `asyncio.gather(return_exceptions=True)`，全部完成，错误聚合 | 多个独立监听者 |
| `serial` | 顺序 `await`，**遇到 bail 值即停** | 需要顺序但允许中止 |
| `bail` | 同步，遇到第一个非 None/False 值即停 | 同步短路 |
| `waterfall` | **环绕中间件**：每个监听者收到 `(args..., next)`，不调 `next` 即否决 | 可改写/拦截，如 `agent/pre-step` |

### 7.3 waterfall 实现（最重要的一个）

```python
# 对应 dsh: events.ts:234
async def waterfall(self, name: str, *args: Any) -> Any:
    listeners = self.listeners_of(name)
    index = -1

    async def nxt() -> Any:
        nonlocal index
        index += 1
        if index < len(listeners):
            listener = listeners[index]
            result = listener(*args, nxt)
            # 监听者可以是同步或异步
            if inspect.isawaitable(result):
                result = await result
            return result
        return await self.final_continuation(name, args)   # 默认 continuation

    return await nxt()
```

**用法示例**（`agent/pre-step`）：

```python
async def on_pre_step(inp, next):
    decision = await next()                    # 先运行下游，拿到默认决策
    if decision.kind == "enter":
        return replace(decision, messages=[m for m in decision.messages if m])
    return decision                            # 不调 next 即否决

ctx.on("agent/pre-step", on_pre_step)
```

**"不调用 next 即否决"是整个扩展机制的核心** —— 监听者可以不委托，直接返回自己的结果，链条就此短路。

### 7.4 监听者顺序

- 注册顺序决定顺序（后注册在后）。
- 支持 `prepend` 选项插到最前（dsh 里审批策略用它覆盖）。
- 支持按 scope 过滤（见模块 07）。

---

## 8. Registry：插件注册表

```python
class RegistryService:
    def __init__(self) -> None:
        self._fibers: dict[type[Any], Fiber] = {}
        self._pending: list[tuple[Fiber, tuple[str, ...]]] = []
        self._waiters: dict[str, set[Fiber]] = {}   # 服务名 → 等待者

    def notify_provided(self, name: str) -> None:
        waiters = self._waiters.get(name)
        if not waiters:
            return
        for fiber in list(waiters):
            if self._fiber_deps_satisfied(fiber):
                waiters.discard(fiber)
                asyncio.create_task(fiber.load())
```

**依赖驱动重载**：服务注销时，所有依赖它的 fiber 也要卸载（回到 PENDING）。这就是 dsh 里"交换两行输出不变；删掉 provider，consumer 永远 PENDING 且不报错"的原因。

---

## 9. 错误类型

```python
class CordisError(Exception):
    def __init__(self, code: str, message: str, *,
                 cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.code = code   # INACTIVE_EFFECT | DUPLICATE_SERVICE | PLUGIN_FAILED
                           # | CIRCULAR_SCOPE_PARENT | SERVICE_UNAVAILABLE
                           # | SERVICE_NOT_FOUND
        self.cause = cause

class ValidationError(TypeError):
    def __init__(self, issues: list[Any]) -> None:
        lines = "\n".join(f"  - {i}" for i in issues)
        super().__init__(f"invalid config:\n{lines}")
        self.name = "ValidationError"
```

---

## 10. 一次完整生命周期的时序

```mermaid
sequenceDiagram
  participant App
  participant Ctx
  participant Fiber
  participant Reg as Registry
  participant Evt as Events

  App->>Ctx: plugin(toolsPlugin)
  Ctx->>Fiber: new Fiber(PENDING)
  Ctx->>Fiber: validate Config
  alt 配置非法
    Fiber-->>App: ValidationError → FAILED
  end
  Ctx->>Reg: 依赖满足?
  alt 缺依赖
    Reg->>Reg: 记入 waiters
    Note over Fiber: 保持 PENDING，不报错
  else 依赖满足
    Fiber->>Fiber: state = LOADING
    Fiber->>Ctx: apply(ctx, config)
    Ctx->>Ctx: provide('tools') → effect 入栈
    Ctx->>Evt: on('tools/pre-execute') → effect 入栈
    Fiber->>Fiber: state = ACTIVE
    Evt-->>App: emit('internal/plugin-loaded')
  end

  Note over App: ... 运行中 ...

  App->>Fiber: unload()
  Fiber->>Fiber: state = UNLOADING
  loop disposer 逆序
    Fiber->>Evt: 撤销 on()
    Fiber->>Ctx: 撤销 provide() → 唤醒依赖它的 fiber 卸载
  end
  Fiber->>Fiber: state = DISPOSED
  Evt-->>App: emit('internal/plugin-unloaded')
```

---

## 11. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| `isolate(name, label)` realm 树 | 只提供 `scoped(key)` 单层作用域 |
| `intercept(name, config)` 按作用域合并配置 | 不做 |
| `volatile` 配置（变化不重挂载） | 不做（配置变化一律重挂载） |
| 服务检查谓词 `Service[check]` | 不做 |
| 事件 `thisArg` 的完整 scope carrier | 简化版：`thisArg` 只做过滤 |
| 插件 `inject` 的 callback 形态 | `ctx.inject(deps, cb)` 作为 `plugin({inject, apply})` 的语法糖 |

---

## 12. 验收标准

M1 完成时，以下全部通过即视为理解到位：

1. **挂载**：函数 / 类 / 对象三种形态插件都能挂载。
2. **依赖驱动**：删掉 provider，consumer 变 `pending` 且**不报错**；provider 回来后 consumer 自动重载。
3. **逆序回滚**：注册 A→B→C，卸载后 disposer 执行顺序为 C→B→A。
4. **卸载中注册**：`UNLOADING` 状态下注册 effect 抛 `INACTIVE_EFFECT`。
5. **生成器 effect**：`yield` 形态中途抛错，已产出的 disposer 仍回滚。
6. **五模式**：每种模式一个测试，验证 bail 条件、waterfall 短路、parallel 聚合错误。
7. **流水线顺序**：`cordis.yaml` 行序交换后，服务可用性结果不变。

**第 2 条是理解本模块的试金石** —— 能自己解释清楚"为什么删掉 provider 不报错"，就真正理解依赖驱动了。

---

## 13. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `context.py` | `vendor/cordis/src/context.ts:71` |
| `service.py` | `vendor/cordis/src/service.ts:42` |
| `fiber.py` `effect()` | `vendor/cordis/src/fiber.ts:418` |
| `fiber.py` `_unload()` | `vendor/cordis/src/fiber.ts:675` |
| `events.py` 五模式 | `vendor/cordis/src/events.ts:32,183,204,217,234` |
| `registry.py` Plugin | `vendor/cordis/src/registry.ts:120-133` |
| Fiber 六态 | `vendor/cordis/src/fiber.ts:147` |
| Effect 类型 | `vendor/cordis/src/fiber.ts:74-95` |
