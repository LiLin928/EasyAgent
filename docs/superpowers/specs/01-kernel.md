# 模块 01：内核（kernel）

- 目录：`src/kernel/`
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
src/kernel/
├── index.ts        统一导出
├── context.ts      Context 类（服务容器）
├── service.ts      Service 抽象基类
├── fiber.ts        Fiber（插件实例）+ effect 栈
├── events.ts       事件派发（五种模式）
├── registry.ts     插件注册表 + Plugin 类型三形态
├── scope.ts        Scope（作用域）
└── schema.ts       配置校验（用 zod）
```

---

## 3. 数据结构

### 3.1 Plugin 三形态

dsh：`vendor/cordis/src/registry.ts:120-133`

```ts
// 对应 dsh: registry.ts Plugin 类型
export interface PluginMetadata<TConfig = unknown> {
  /** 日志与诊断名 */
  readonly name: string
  /** zod schema，加载前校验 config */
  readonly Config?: z.ZodType<TConfig>
  /** 依赖的服务名；全部可用才加载，缺失则等待 */
  readonly inject?: readonly string[]
  /** 本插件提供的服务名 */
  readonly provide?: string | readonly string[]
}

/** 三形态之一：函数式 */
export type PluginFunction<T = unknown> = PluginMetadata<T> &
  ((ctx: Context, config: T) => void | Promise<void>)

/** 三形态之二：类式（new 调用，constructor 即 apply） */
export type PluginClass<T = unknown> = PluginMetadata<T> &
  (new (ctx: Context, config: T) => unknown)

/** 三形态之三：对象式 */
export interface PluginObject<T = unknown> extends PluginMetadata<T> {
  apply(ctx: Context, config: T): void | Promise<void>
}

export type Plugin<T = unknown> =
  | PluginFunction<T>
  | PluginClass<T>
  | PluginObject<T>
```

**为什么要有三种形态**：函数最简洁（一次性注册）；类适合携带状态与服务基类；对象式方便写 `inject` 元数据。dsh 三者都支持，实际用得最多的是对象式（因为 `inject` 与 `Config` 是静态元数据，类/函数也能挂，但对象最自然）。

### 3.2 Effect 类型（可撤销副作用）

dsh：`vendor/cordis/src/fiber.ts:74-95`

```ts
/** 一个 disposer：调用即撤销此前注册的东西 */
export type Disposable<T = unknown> = () => T | Promise<T>

/**
 * 对应 dsh: fiber.ts Effect 类型
 * 四种形态：同步 disposer / 同步迭代器 / 异步 disposer / 异步迭代器
 */
export type Effect =
  | Disposable
  | Iterable<Disposable>
  | Promise<Disposable>
  | AsyncIterable<Disposable>
```

**设计要点**：允许"生成器形态"意味着 `ctx.effect()` 可以被写成 `function*`，边产出边注册。这对"注册一批工具"这类场景很自然：

```ts
ctx.effect(function* () {
  for (const tool of tools) yield ctx.tools.register(tool)
}, 'register tools')
```

### 3.3 Fiber 六态

dsh：`vendor/cordis/src/fiber.ts:147`

```ts
// 对应 dsh: fiber.ts FiberState
export const FiberState = {
  PENDING:   'pending',    // 已声明但依赖未满足
  LOADING:   'loading',    // apply() 执行中
  ACTIVE:    'active',     // 已加载，服务可用
  FAILED:    'failed',     // apply() 抛出或配置非法
  UNLOADING: 'unloading',  // 正在执行 disposer 链
  DISPOSED:  'disposed',   // 完全卸载
} as const

export type FiberStateValue = typeof FiberState[keyof typeof FiberState]
```

**六态为什么不是四态**：`UNLOADING` 与 `DISPOSED` 分开是必要的——正在卸载时不得再注册新 effect（会立即抛 `INACTIVE_EFFECT`），但此时 disposer 还在跑，某些清理逻辑需要知道自己处于卸载中。

### 3.4 Scope（作用域）

```ts
// 对应 dsh: packages/core/scope 的 ScopeKey
export type ScopeKey = object   // 不透明，按引用比较

export interface Scope {
  readonly ctx: Context
  dispose(): Promise<void>
}
```

**作用域的唯一语义**：某项注册要么是全局的（`key === undefined`），要么属于恰好一个 scope。**只有两层，不做多级继承**。

---

## 4. Context：服务容器

dsh 用 Proxy 拦截属性访问触发服务解析。本实现用**显式解析**（见总纲 3.2 的简化声明），因为：

1. TS/JS 的 Proxy 对 `await`、`instanceof`、结构类型推断都会产生微妙问题；
2. 显式 `ctx.resolve('tools')` 在 debugger 里能设断点，学习时更直观。

### 4.1 接口

```ts
// 对应 dsh: context.ts:71（Proxy 版）；本实现改为显式解析
export class Context {
  readonly fiber: Fiber
  readonly events: EventsService
  readonly registry: RegistryService

  /** 子上下文：原型继承当前上下文，用于插件内部再挂插件 */
  extend(meta?: Record<string, unknown>): Context

  /** 作用域化上下文：只读可见、注册随 scope 回收 */
  scoped(key: ScopeKey): Context

  /** 解析服务；缺失时抛 ServiceNotFoundError */
  resolve<T>(name: string): T

  /** 解析可选服务；缺失返回 undefined（用于"可选能力"） */
  tryResolve<T>(name: string): T | undefined

  /** 注册副作用，返回 disposer */
  effect(body: Effect, label?: string): Promise<void>

  /** 挂载一个插件，返回 Fiber */
  plugin(p: Plugin, config?: unknown): Fiber

  /** 声明依赖并在依赖满足时执行回调 */
  inject(deps: string[], callback: (ctx: Context) => void | Promise<void>): Fiber

  /** 监听事件（内部就是 effect） */
  on<K extends keyof EventMap>(name: K, listener: Listener<K>): void

  /** 注册服务（内部就是 effect） */
  provide(name: string, value: unknown): void

  /** 派发事件 */
  emit<K extends keyof EventMap>(name: K, ...args: EventArgs<K>): void
  parallel<K extends keyof EventMap>(name: K, ...args: EventArgs<K>): Promise<void>
  serial<K extends keyof EventMap>(name: K, ...args: EventArgs<K>): Promise<unknown>
  bail<K extends keyof EventMap>(name: K, ...args: EventArgs<K>): Promise<unknown>
  waterfall<K extends keyof EventMap>(name: K, ...args: EventArgs<K>): Promise<unknown>
}
```

### 4.2 服务解析算法

```
resolve(name):
  1. 从当前 Context 沿原型链向上找 _services.has(name)
  2. 找到则返回
  3. 未找到 → 检查全局注册表中是否有"已注册但依赖未满足"的提供者
     - 有 → 抛 ServiceUnavailableError（附带谁在等它）
     - 无 → 抛 ServiceNotFoundError
```

**为什么要区分这两种错误**：dsh 里"提供者存在但依赖未满足"是**合法等待状态**，不是错误。诊断时看 `fiber.state === 'pending'` 就知道；而"根本没人提供"才是真错误。这个区分对学习很重要——它解释了为什么 `cordis.yaml` 行序无关。

### 4.3 服务生命周期绑定

```ts
// 对应 dsh: service.ts:42 Service 构造即 provide
provide(name, value): void {
  this.ctx.effect(() => {
    this.ctx._services.set(name, value)
    return () => this.ctx._services.delete(name)   // disposer 即注销
  }, `provide(${name})`)
}
```

**注册本身就是一条 effect** —— 提供者的 fiber 卸载时，服务自动消失。这是 dsh 里最关键的一句话。

---

## 5. Service 基类

```ts
// 对应 dsh: service.ts:11
export abstract class Service {
  protected readonly ctx: Context
  readonly name: string

  constructor(ctx: Context, name: string) {
    this.ctx = ctx
    this.name = name
    // 构造即注册；随 fiber 卸载自动注销
    ctx.provide(name, this)
  }
}
```

使用方式：

```ts
export class ToolsService extends Service {
  constructor(ctx: Context) {
    super(ctx, 'tools')
  }
  register(def: ToolDefinition): Disposable { /* ... */ }
}

// 插件里
ctx.plugin({
  name: 'tools',
  inject: [],
  apply(ctx) { new ToolsService(ctx) },
})
```

**为什么用抽象类而不是 interface**：因为"注册"这个动作必须发生在构造里，interface 无法承载。这也是 dsh 词汇表明确要求的——Service Definition 必须是 Service 子类或具体注册表，**绝不是 TypeScript interface**。

---

## 6. Fiber：插件实例

### 6.1 核心状态

```ts
// 对应 dsh: fiber.ts
export class Fiber {
  state: FiberStateValue = FiberState.PENDING
  readonly disposables: Disposable[] = []   // effect 栈
  private readonly _effectsMeta: EffectMeta[] = []   // 诊断用
}
```

### 6.2 加载流程

```
plugin(p, config):
  1. 校验 config（p.Config?.parse）→ 非法则 FAILED，抛 ValidationError
  2. 检查 inject 依赖：全部 resolve 得通？
     - 否 → PENDING，注册到"等待依赖"表，返回
     - 是 → 继续
  3. LOADING
  4. 规范化 p 为 apply(ctx, config) 并调用
     - 抛错 → FAILED，回滚已注册的 effect
     - 成功 → ACTIVE
```

### 6.3 卸载流程（这是最需要理解的部分）

```ts
// 对应 dsh: fiber.ts:675 _unload
async unload(): Promise<void> {
  if (this.state === FiberState.UNLOADING || this.state === FiberState.DISPOSED) return
  this.state = FiberState.UNLOADING
  // 逆序执行 —— 后注册的先撤销
  for (const dispose of [...this.disposables].reverse()) {
    await dispose()
  }
  this.disposables.length = 0
  this.state = FiberState.DISPOSED
  this.ctx.registry.notifyUnloaded(this)
}
```

**逆序为什么重要**：假设插件先注册了 `tools` 服务，又从 `approval` 取了引用。卸载时若正序，会先注销 `tools`，但此时还有代码在用它；逆序则先撤销上层依赖，再撤销基础服务。这与资源获取顺序相反，符合常识。

### 6.4 effect 栈

```ts
// 对应 dsh: fiber.ts:418
async effect(body: Effect, label = 'anonymous'): Promise<void> {
  if (this.state === FiberState.UNLOADING) {
    throw new CordisError('INACTIVE_EFFECT', 'cannot register an effect while unloading')
  }

  const push = (d: Disposable) => {
    this.disposables.push(d)
    this._effectsMeta.push({ label, children: [] })
  }

  if (typeof body === 'function') {
    push(body as Disposable)
  } else if (Symbol.iterator in body) {
    for (const d of body as Iterable<Disposable>) push(d)   // 立即全部注册
  } else if (Symbol.asyncIterator in body) {
    for await (const d of body as AsyncIterable<Disposable>) push(d)  // 边产出边注册
  } else {
    push(await body)
  }
}
```

**生成器形态的意义**：`AsyncIterable` 时"边产出边注册"，意味着如果生成过程中途抛错，**已经产出的 disposer 仍然在栈上**，会被正确回滚。这是"部分成功也要清理"的正确做法。

---

## 7. 事件系统

### 7.1 EventMap：通过声明合并扩展

```ts
// src/kernel/events.ts
export interface EventMap {
  // 内核自身的事件
  'internal/plugin-loaded': [fiber: Fiber]
  'internal/plugin-unloaded': [fiber: Fiber]
}

// 任何模块都可以扩展（对应 dsh 的 declare module 声明合并）
declare module './events.ts' {
  interface EventMap {
    'session/event': [session: Session, event: SessionEvent]
    'agent/status': [agent: Agent, status: AgentStatus]
    // ...
  }
}
```

### 7.2 五种派发模式

dsh：`vendor/cordis/src/events.ts:32`

| 模式 | 语义 | 何时用 |
|---|---|---|
| `emit` | 同步调用所有监听者，**不等待**，返回值忽略 | 纯通知，如 `agent/status` |
| `parallel` | `Promise.allSettled`，全部完成，错误聚合成 `AggregateError` | 多个独立监听者，互不影响 |
| `serial` | 顺序 `await`，**遇到 bail 值即停** | 需要顺序但允许中止，如 `agent/turn-stopping` |
| `bail` | 同步，遇到第一个非 null/false/undefined 值即停 | 同步短路 |
| `waterfall` | **环绕中间件**：每个监听者收到 `(args..., next)`，不调 `next` 即否决 | 可改写/拦截，如 `agent/pre-step` |

### 7.3 waterfall 实现（最重要的一个）

```ts
// 对应 dsh: events.ts:234
async waterfall(name: string, ...args: unknown[]): Promise<unknown> {
  const listeners = this.listenersOf(name)
  let i = -1
  // 末参 next 作为"继续"入口；全部监听者跑完后调用最终 continuation
  const next = async (): Promise<unknown> => {
    i++
    if (i < listeners.length) {
      return listeners[i](...args, next)
    }
    return this.finalContinuation(name, args)
  }
  return next()
}
```

**用法示例**（`agent/pre-step`）：

```ts
ctx.on('agent/pre-step', async (input, next) => {
  // 先运行下游，拿到默认决策
  const decision = await next()
  // 再改写
  if (decision.kind === 'enter') {
    return { ...decision, messages: decision.messages.filter(isNotEmpty) }
  }
  return decision
})
```

**"不调用 next 即否决"是整个扩展机制的核心** —— 监听者可以不委托，直接返回自己的结果，链条就此短路。

### 7.4 监听者顺序

- 注册顺序决定顺序（后注册在后）。
- 支持 `prepend` 选项插到最前（dsh 里审批策略用它覆盖）。
- 支持 `thisArg` 作用域过滤（见模块 07）。

---

## 8. Registry：插件注册表

```ts
export class RegistryService {
  private readonly _fibers = new Map<Plugin, Fiber>()
  private readonly _pending: Array<{ fiber: Fiber; deps: string[] }> = []
  private readonly _waiters = new Map<string, Set<Fiber>>()   // 服务名 → 等待者

  /** 服务注册时唤醒等待者 */
  notifyProvided(name: string): void {
    const waiters = this._waiters.get(name)
    if (!waiters) return
    for (const fiber of [...waiters]) {
      if (fibersDependenciesSatisfied(fiber)) {
        waiters.delete(fiber)
        void fiber.load()
      }
    }
  }
}
```

**依赖驱动重载**：服务注销时，所有依赖它的 fiber 也要卸载（回到 PENDING）。这就是 dsh 里"交换两行输出不变；删掉 provider，consumer 永远 PENDING 且不报错"的原因。

---

## 9. 错误类型

```ts
export class CordisError extends Error {
  constructor(
    readonly code:
      | 'INACTIVE_EFFECT'        // 卸载中注册
      | 'DUPLICATE_SERVICE'      // 重复提供
      | 'PLUGIN_FAILED'          // apply 抛出
      | 'CIRCULAR_SCOPE_PARENT'  // scope 父子成环
      | 'SERVICE_UNAVAILABLE'    // 提供者存在但依赖未满足
      | 'SERVICE_NOT_FOUND',     // 无人提供
    message: string,
    options?: ErrorOptions,
  ) { super(message, options); this.name = 'CordisError' }
}

export class ValidationError extends TypeError {
  constructor(readonly issues: z.ZodIssue[]) {
    super('invalid config:\n' + issues.map(i => `  - ${i.message} (at ${i.path.join('.')})`).join('\n'))
    this.name = 'ValidationError'
  }
}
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
| 事件 `thisArg` 的完整 scope carrier | 简化版：`thisArg` 只做过滤，不做类型路由 |
| 插件 `inject` 的 callback 形态 | 只实现 `plugin({ inject, apply })`，`inject(deps, cb)` 是语法糖 |

---

## 12. 验收标准

M1 完成时，以下全部通过即视为理解到位：

1. **挂载**：函数 / 类 / 对象三种形态插件都能挂载。
2. **依赖驱动**：删掉 provider，consumer 变 `pending` 且**不报错**；provider 回来后 consumer 自动重载。
3. **逆序回滚**：注册 A→B→C，卸载后 disposer 执行顺序为 C→B→A。
4. **卸载中注册**：`UNLOADING` 状态下 `ctx.effect()` 抛 `INACTIVE_EFFECT`。
5. **生成器 effect**：`function*` 形态中途抛错，已产出的 disposer 仍回滚。
6. **五模式**：为每种模式写一个测试，验证 bail 条件、waterfall 短路、parallel 聚合错误。
7. **水槽顺序**：`cordis.yaml` 行序交换后，服务可用性结果不变。

**第 7 条是理解本模块的试金石** —— 如果这一条能自己解释清楚，就真的懂了。

---

## 13. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `context.ts` | `vendor/cordis/src/context.ts:71` |
| `service.ts` | `vendor/cordis/src/service.ts:42` |
| `fiber.ts` `effect()` | `vendor/cordis/src/fiber.ts:418` |
| `fiber.ts` `_unload()` | `vendor/cordis/src/fiber.ts:675` |
| `events.ts` 五模式 | `vendor/cordis/src/events.ts:32,183,204,217,234` |
| `registry.ts` Plugin | `vendor/cordis/src/registry.ts:120-133` |
| Fiber 六态 | `vendor/cordis/src/fiber.ts:147` |
| Effect 类型 | `vendor/cordis/src/fiber.ts:74-95` |
