# DeepSeek Harness（dsh）架构与方案设计解析

> 分析对象：`D:\4-MyProject\dsh`，`@deepseek-ai/dsh-root` v0.2.1-rc.5（MIT，DeepSeek AI 开源，developer preview）
> 证据来源：源码、`docs/architecture.zh.md`、`docs/subsystems/*`、`docs/capability-seams.md`（由 `scripts/gen-doc-graphs.ts` 生成）、`docs/module-graph.md`、各包 README
> 本文定位：不是代码走读，而是**复用这套设计所需的方案说明**——语言选型、分层、扩展模型、核心机制与工程约束。

---

## 一、结论先行

dsh 是一个**"一切皆插件"的 AI Agent 宿主（harness）**。它没有特权内核：模型适配器、工具注册表、会话日志、**agent 循环本身**都是插件，都能被配置替换。

一句话概括其设计哲学：

> 应用 = 一棵由有序 patch 拼出来的 Cordis 插件树；
> 能力 = 扁平命名空间里的服务缝（seam）；
> 差异化 = 外化成 YAML 层叠 + preset 子树在不同时点重新求值。

由此得到三条可复用的工程结论：

1. **可替换性做在服务缝上**，不做在"扩展 API"上——换一个 provider（`fs-local` → `fs-sandbox`）就让整条产品链路改变，无需 fork。
2. **持久化与可回放是硬约束**："模型可见 ⟺ 已记录"（Model-visible ⟺ logged），会话日志成为唯一真源，前端全量降级为投影。
3. **失败一律 fail-closed**：沙箱无 runner、审批无应答者、子 agent 找不到后端，全部向上报错而不是降级放行。

---

## 二、技术语言选型

| 层 | 语言 / 运行时 | 说明 |
|---|---|---|
| 主体（≈99%） | **TypeScript**（`strict` + `noImplicitAny`）、**ESM**（`"type": "module"`） | 5,229 个 `.ts` + 664 个 `.tsx`；Node `^22.19 \|\| >=24`，target ES2024 |
| 包管理与构建 | **pnpm 11** workspaces（343 包）、**tsdown**(rolldown) 打包、`tsc -b` 项目引用 | `tsconfig.host.json` / `tsconfig.client.json` 双"编译面"分离 |
| 前端 | **React 18** + Vite 8（`apps/web` 仅壳）+ lightningcss | 明确禁止 Tailwind 与第三方组件库；客户端插件各自打包 |
| 桌面 | **Electron**（主进程 + 私有 `desktop-host` 子进程） | 复用完整 Web 应用，不另写一套 UI |
| 原生扩展 | **C11**（Linux 静态 musl、macOS Node-API v8） | 仅约 300 行，做 Landlock 限制器与 flock 文件锁 |
| Python | **Python SDK**（薄客户端 + 平台 wheel 打包 Node 运行时） | 不重写核心，只做嵌入 |
| 测试 | Vitest / jsdom / Playwright（Chromium、WebKit） | 覆盖率门禁**按文件 100%** |

**为什么是 TypeScript**：Agent 宿主的复杂度集中在**类型化事件、流式响应、工具 schema、跨进程 RPC**——恰是 TS 类型系统最能压低成本之处。`SessionEventMap` 用声明合并让各包扩展持久事件，`deriveMessages` 的判别联合在编译期禁止非法组合；同时前后端同语言，客户端可直接消费 Host 的生成类型图（见第八章 typert）。

---

## 三、总体分层

```
┌──────────────────────────────────────────────────────────────────┐
│ 应用载体 apps/                                                     │
│   cli（唯一入口 dsh）· web（Vite 壳）· desktop（Electron）·         │
│   desktop-host · plugin-market-generator                           │
├──────────────────────────────────────────────────────────────────┤
│ 组装层 profile / bundle / patch                                    │
│   web · headless · sdk · sdk-minimal · acp · desktop               │
│   层序：bundle → profile patch → home patch → --patch overlay      │
├──────────────────────────────────────────────────────────────────┤
│ 界面层 host/ + api/ + client/                                      │
│   host: webserver, frontend-static, directory-picker…              │
│   api:  Typert RPC gateway, remotes, session/workspace-controller  │
│   client: 57 个 ui-* 插件（React），slot + keyed renderer 装配     │
├──────────────────────────────────────────────────────────────────┤
│ 能力层（seam 三角色：Definition / Provider / Consumer）             │
│   core 主轴 · llm · fs · shell · subprocess · sandbox · ssh ·      │
│   terminal · ptc-runtime · skill · mcp · subagent · workflow ·     │
│   jobs · todo · plan · goal · schedule · compaction · context ·    │
│   spill · guard · web · browser-use · computer-use · lsp ·         │
│   document · deliverables · session · session-query · attachment · │
│   storage · credentials · settings · telemetry …                   │
├──────────────────────────────────────────────────────────────────┤
│ 框架层 vendor/（源码级收编的 Cordis）                               │
│   Context(Proxy) · Service · Fiber · effect · 五种事件派发          │
├──────────────────────────────────────────────────────────────────┤
│ 原生层 native/system（C11：landlock-run / flock）                   │
└──────────────────────────────────────────────────────────────────┘
```

规模：**343 个包、约 88k 行 `src` 源码、99 个 `ctx.*` 服务、73 个工具包、96 个 base 插件条目**。`packages/` 按能力族分 58 个组，每组一份 README 充当权威包地图。

---

## 四、核心设计逻辑：一切皆插件

### 4.1 框架原语（vendor/cordis）

Cordis 被"源码级收编"而非作为 npm 依赖，以便审计、打补丁、钉版本（留有 24 条本地修改记录）。

**Context 是 Proxy 化的服务容器**（`vendor/cordis/src/context.ts:71`）：

```ts
const self = new Proxy<this>(this, ReflectService.handler)
this.reflect = new ReflectService(self); this.registry = new RegistryService(self)
this.events  = new EventsService(self);  this.logger  = new LoggerService(self)
```

读 `ctx.tools` 即触发服务解析，因此**消费方只认 key，不认实现**。三个子上下文构造器：`extend(meta)` 原型继承、`isolate(name, label)` 同名服务独立解析（相同 label 共享即"realm"）、`intercept(name, config)` 按作用域合并配置。

**Service 构造即注册**（`service.ts:42`）——注册本身就是一条可撤销 effect：提供者 fiber 卸载，服务随之消失。

**插件三形态**（`registry.ts:120`）：`Function(ctx, cfg)` / `Constructor` / `Object.apply(ctx, cfg)`，共享元数据 `name / Config / inject / provide / intercept`。

**Fiber 六态**（`fiber.ts:147`）：`PENDING → LOADING → ACTIVE / FAILED / UNLOADING / DISPOSED`。核心是**依赖驱动**：`inject` 是持续跟踪而非启动检查，依赖消失即卸载、回来即重载。因此 **`cordis.yml` 行序不代表加载顺序**。

**五种事件派发**（`events.ts:32`）：`emit`（同步不等）、`parallel`（allSettled + AggregateError）、`serial`、`bail`、`waterfall`（环绕中间件，末参 `next`，不调用即否决）。这是全部扩展点的语义基础。

**可逆副作用**：`ctx.effect(execute, label)` 要求返回 disposer，卸载时逆序执行、支持异步、幂等——HMR 与"插件整体拆除"的物理基础。

### 4.2 组合模型：空根 + 有序 patch

**profile 的根配置永远是空数组**（`apps/cli/src/profile-boot.ts:84`）。启动等价于"空 `cordis.yml` + 有序 patch 列表"，`boot()` 只挂**一个** `cordis:include` 根条目，其余内容全是对它的 patch。

层序（`packages/boot/app-boot/src/profile-context.ts:74`）：

```ts
const patches = structuredClone([
  ...readBundlePatches(...),                                   // 1. bundle 层（按 dsh.profile.bundles 顺序）
  ...loadOptionalPatches(ctx.patchPath),                       // 2. profile 自己的 cordis.patch.yml
  ...loadOptionalPatches(join(ctx.home, 'cordis.patch.yml')),  // 3. home 级用户 patch
  ...context.overlays,                                         // 4. --patch 命令行覆盖
])
```

patch 语义只有一份实现 `applyEntryPatches`（`vendor/include/src/index.ts:59`）：按 `id` 定位、**整块替换 `config`（不合并，故每个 bundle 必须复述完整配置）**、`- insert:` 立即建索引使后层能命中前层新插入的行。`dsh --dump-config` 与真实启动走同一代码路径，**不可能漂移**。

内置 profile：`web`（base+web-app）、`headless`、`sdk`、`acp`、`sdk-minimal`（唯一不依赖 base 的独立树）。

### 4.3 能力缝（Seam）与 agent 组合

每个能力由三角色组成：**Service Definition**（`ctx.<key>` 契约）→ **Service Provider**（可替换实现）→ **Consumer**（通常是 `tool-*`）。`dsh-shell` / `bash-local` / `tool-bash` 是规范范例。

三条硬约束：① Definition 只定义契约不持实现；② **消费者写死能力名而非实现**，因此替换 provider 时消费者自动"卸载-重载"拿到新实例；③ 缝若无 Provider，消费方永久 PENDING——这是**合法状态而非错误**。

**"让某个会话拥有不同能力集"用 preset**：`packages/preset/agent-preset` 用普通 Cordis YAML 声明 agent 子插件树，以 Loader `EntryTree` 子树 + `isolate` realm 挂载（`agent-preset-registry/src/mount.ts:205`），并强制校验：

```ts
const leaked = leakedServices(ctx, ctx.fiber)
if (leaked.length > 0) throw new Error(`Preset services require isolate realms: ${leaked.join(', ')}`)
```

即 preset 提供的服务若泄漏到 root realm，**挂载直接失败**——隔离是强制的，不是约定。

### 4.4 运行时自修改与插件市场

`packages/extensions` 的 "extensions" 指**只读运行时 API 发现 + 进程内动态包执行**，不是持久安装：`tool-cordis` 暴露 `cordis_inspect_list/query` 只读工具，Host 半在 `node:vm` realm 执行，Client 半只有 `React/console/styles/host` 四个名字（无 `fetch/setTimeout`）。沙箱隔离全局但官方明说"**不是安全边界，等同 bash 权限**"。

市场 `ctx.pluginMarket` 只读配置的 index URL（格式由 `util/plugin-market-index` 纯库校验）；**安装一律走 `pluginManager.installBundle`**——在 profile 目录跑 pnpm（hoisted、`autoInstallPeers:false` 确保共享同一份 cordis）、下载前做 `engines.dsh`/`peerDependencies` 匹配、失败回滚 `package.json`+lockfile。`apps/plugin-market-generator` 是离线 index 生成器，**不执行第三方代码**。

---

## 五、Agent 运行时（core 主轴）

一个**步骤** = 一次模型请求 + 它触发的工具执行；一个**轮次** = 零或多个步骤，从领取首条输入开始，到不再欠工作结束。

### 5.1 契约与实现分离

`packages/core/agent` 只声明契约（`Agent`、`AgentRegistry`/`ctx.agents`、`agent/*` 事件词汇、`Inbox`）；`packages/core/agent-loop` 的 `ReactLoopAgent` 是唯一具体实现。**插件只依赖 `agent`，绝不依赖 `agent-loop`**——默认循环因此可替换。

状态机只有三态（`agent-loop/src/agent.ts`）：

```ts
type Phase =
  | { kind: 'idle'; lastTurn: number }
  | { kind: 'maintenance'; abort: AbortController; lastTurn: number; wakeRequested: boolean }
  | { kind: 'running'; abort: AbortController; turn: number; step: number; wakeRequested: boolean }
```

`status` 只有 `idle | running`——维护任务独占"真正的空闲相位"但不算第三种状态。创建的返回 `AgentHandle{agent, dispose()}`，**disposer 是能力**：只有创建者能拆除；`ctx.agents.get(id)` 只给裸 `Agent`。

`wakeRequested` 实现**唤醒闩存**：maintenance 期间或已 abort 时到来的 wake 被锁存，收敛后重放（`disposed` 取消永不闩存）。

### 5.2 轮次流程

```
turn/start
  领取 next-step 输入 + 一条排队消息
  system-prompt/assemble（waterfall）→ agent/pre-step（waterfall）
     reject → 关闭该 turn 且不花模型调用 | enter(messages)
     step/start
     agent/request（waterfall）→ prepareCall()      任一异步阶段取消都不提交 system 与 users
     逐节点 reconcile system/message、append user/message、按需记 request/header
     工具增删记 developer/message（tool-addition/removal，addition 带 headerSeq）
     从日志 deriveMessages() 冻结历史
     llm/stream（waterfall）→ 流式 chunk
     tool/call* → tools/pre-execute → tools/execute → tools/post-execute → tool/result*
     step/end
     自然停止且队列空 → agent/turn-stopping（serial）
turn/end
```

关键取舍：

- **`agent/pre-step` 的 reject 是权威且不可撤销的**：claim 的消息既不能回滚也不能再作为 user 进入。
- **`max-tokens` 粘滞**：任一步触顶，后续完成步不得降级 turn 结论。
- **重试不重跑 pre-step/users**：`agent/request-error` 返回 `{kind:'retry'}` 时循环只重新 prepare + reconcile 同一份已渲染 assembly；恢复策略完全外置到插件（`dsh-llm-retry`）。
- **一次 attempt 一次结算**：中断流若已交付文本记 `assistant/message{interrupted}`，否则记 `assistant/attempt{stream}`；`agent/assistant-stream` 的 chunk 是瞬时的，只有 `end.committed` 与持久化对应。
- **请求里没有 `system` 字段**：系统提示是派生历史里的 surface 节点（见 5.4）。

### 5.3 会话日志：唯一真源

**仅追加日志 + 表面投影**。`SessionEventMap` 用声明合并扩展，工具包直接：

```ts
declare module '@deepseek-ai/dsh-session/types' {
  interface SessionEventMap {
    'tool/ptc-dispatch-start': PtcDispatchStartEventData
    'tool/ptc-dispatch': PtcDispatchEventData
  }
}
```

`SessionEvent` 是恰当的判别联合，`SurfaceEventType` 只有 5 个（system/developer/user/assistant message + tool/result），**非表面事件在编译期就禁止携带表面元数据**。`ignorable?: true` 是兼容机制：不认识的类型若无此标记，读者**必须拒绝**重建会话——默认 required，宁可过度拒绝也不静默丢弃。

`deriveMessages()` 由 `SurfaceManager` 增量缓存：纯尾部增长 O(新节点)，`contentGeneration` 变化（replace 或 message projection）才整表重建。**空内容 assistant/message（max-tokens 只带 usage）派生出 `null`，不进历史**。

**投影 seam** `ctx.sessionProjections` 是状态驱动单元注册表：`ProjectionDefinition{key, stateSchema, init, apply, wire?, stateVersion}`——纯同步 fold，不关心的事件必须返回同一引用（零工作），框架拥有订阅与变更通知。载重规则：**携带状态的事件必须携带完整变更后状态，不能只带 delta**。

**持久化**（`session-persistence-jsonl`）：

- 布局 `<root>/--<normalized-cwd>--/<encoded-id>/session.vN.jsonl[.zstd]`；SessionId 是未校验品牌串，必须先 `encodeSegment()` 单段转义（防 `../`、NUL、跨平台冲突）。
- **多条独立 zstd frame**：头一行一帧，之后每批 append 一帧，带 checksum；`compression:'none'` 是可外部消费的纯文本 JSONL。
- `create()` 不写盘；首个 append 用 no-overwrite 发布 header+首批并 fsync；每批 append+fsync 失败回滚到先前长度；**已提交事件永不重写**。
- 崩溃恢复：保留中断的最后一 turn，经 `repair.ts` 的 `openTurnClosers()` 补合成 closer（`TOOL_NOT_STARTED` / `TOOL_OUTCOME_UNKNOWN`）；残缺末行丢弃，残缺末帧只取完整解码记录并在首批前截断重写。
- **代际共存**：同目录可共存 v0…v4，运行时选数字最高一代；写打开做"单遍解码+迁移 → 临时文件分块编码 → Worker 线程校验 → 重查 source revision → 排他发布"，**源文件字节不变**。读打开不发布升级。
- `SESSION_FORMAT_VERSION = 4` 单调整数无 major/minor，只在既有判别器无法阻止不安全解释时 bump；迁移链 `session-format/chain.ts` 强制 `to === from + 1` 且 0…current-1 每步存在，否则 `SessionFormatUnsupportedMigrationError`。

> 注：`STORAGE_SQLITE_SCHEMA_VERSION` 与 `SESSION_QUERY_SQLITE_SCHEMA_VERSION` 是投影缓存/查询索引库的版本，与会话日志版本无关。

### 5.4 系统提示：历史里的节点 0

`ctx.systemPrompt` 有四类可注册物，全部 scope 感知（scoped 同名**遮蔽** global）：

- `PromptSection{name, order, text, interpolate?, complete?}`——`complete:true` 的段在 waterfall 之后被**恢复为唯一段**（两个 complete 段即装配失败，监听者无法篡改）。
- `PromptContext`——缓存安全的动态上下文，最后以 **user 角色快照**落地（`Current runtime context. This snapshot supersedes earlier runtime-context snapshots.`）。
- `tools(provider)` → `ToolProviderResult{schemas, knownNames}`——`knownNames` 是 restriction 前全名集，用于区分"配置打错"与"本 scope 故意隐藏"。
- `variable(name, provider)`——`{{var}}` 插值。

顺序集中分配在 `SECTION_ORDERS`（`HARNESS_IDENTITY:-1000` … `TOOL_*:1000–3000` … `HARNESS_SOURCE:10000`）与 `CONTEXT_ORDERS`，注释直白：**进程相关路径与端点不进缓存前缀**。

**核心机制：系统提示不是请求字段，而是派生历史的 surface node 0**。因此 KV/prefix cache 命中取决于"早前消息与声明是否字节一致"：

| 情形 | 行为 |
|---|---|
| 渲染文本不变 | 保留缓存前缀，不追加任何系统事件 |
| 文本变化且它是 node 0 | **原地 replace**，请求从第一个 token 起 miss |
| 路由支持 `systemPromptUpdate: 'in-history'` 且同一 request series | 变化**追加在已缓存历史之后**，前缀到该点仍可复用 |
| 任何 tool 定义变化 | 从第一个被改的请求 token 起失效 |

`refreshContext()` 只重算 runtime context 提供者，**不再跑 sections/tools/variables 的 provider 与 waterfall**，避免在已提交用户消息之后改动 system。

### 5.5 工具系统

**作用域化注册表**（`ctx.tools`）：`register` / `restrict` / `guard` / `schemas` / `executionMode`。可见集由 `ScopedLayers.chainLayers(scope)` 逐层继承（近祖遮远祖）。`restrict()` 只在 scoped context 可用，**只过滤"继承面"、不剥离本层注册**——否则子 agent 的结构化输出工具会被自己的能力过滤器干掉。

`ToolDefinition extends ToolSchema`，**强制声明规范输出**：

```ts
interface ToolDefinition extends ToolSchema {
  readonly output: ToolOutputDefinition      // {schema, render(args,value), presentationMeta?}
  execute(args: unknown, exec: ToolRunContext): Promise<unknown>
  projectContent?(exec, result): ContentBlock[] | undefined   // post-execute 前安装
  finalizeContent?(exec, result): ContentBlock[] | undefined  // 最后一次纯内容不变量，全纯不抛
  timeoutMs?: number                     // 永远不发模型（schemas() 只白名单三字段）
  isConcurrencySafe?(args): boolean      // 只有严格 true 才并行；抛错/缺省=独占
  presentCall?(args): ToolCallView | undefined     // 纯，流式与重放都可调
  presentResult?(args, result): ToolResultView | undefined
}
```

`timeoutMs` 由 `tools/execute` 包装器执行，工具本体不感知——**计时与终止分离**。

**执行流水线（顺序载重）**：

```
tools/pre-execute（waterfall，allow|deny|cancel|ask）
  → ask 走 ctx.approval 一次性审批（缺失/取消/拒绝一律 deny，绝不 fail-open）
  → 单调 guards（只能 deny，不能推翻 deny；global 先于 scope 链）
  → tools/execute（around：超时/重试/指标；只能换 exec.signal，注册表会重新融合原调用者 signal）
  → 工具体（fs 写改走 fs/write-intent / fs/edit-intent）
  → projectContent → tools/post-execute（accept|block + additionalContexts）
  → 外层规范化（异常 → isError）→ finalizeContent → tools/result（同步 emit，冻结无损 JSON）
```

`cancel` 与 `deny` 语义隔离：**取消不是策略拒绝**；"参数改写"被显式排除（args 已记录并展示）。`ToolExecutionToken` 是不透明 branded symbol，调用者无法伪造执行身份。

**并发**：先分类 `exclusive`（单独成 barrier）与 `parallel`（有界滚动池 `maxParallelToolCalls`），**每次启动前重新分类**；dispatch 可重叠，但 policy/post/结果严格按模型顺序提交（`commitReady()` 只在连续槽位就绪时推进）；abort 时为未启动 call 补记合成错误结果以保证重放合法。

**PTC 折叠**：`mode:'ptc'` 下模型只能直调 `run_code`，其余名字在进入策略流水线**之前**就被确定性拒绝为 `UNKNOWN_TOOL`——"绝不让策略监听去审批一个注定失败的调用"。

### 5.6 Scope 机制

零依赖库（位于模块图底部，供 session/system-prompt 消费而无环）：

```ts
type ScopeKey = object                                    // 不透明、按引用比较
type Scoped<T> = object & { readonly [ScopedBrand]: T }  // 仅路由的事件接收者
```

`scopeTarget(base, key)` 造出 carrier——**真实 subject 走事件 payload，carrier 只是 `this`**，故作用域过滤与类型检查同时成立。一条父子关系支撑**双向**语义：视图**向下**继承，事件准入**向上**扩展。

每个 Agent 在构造时 `createScope(loopCtx, this)`（**以 Agent 对象本身为 key**），其 `ctx` 即 `scope.ctx`，注册互不串味、随 dispose 回卷。这是 `restrict()`/遮蔽/waterfall scope 过滤的共同基础。

### 5.7 LLM 适配器 seam

词汇表 provider-neutral 且 mapped-interface 可扩展。`StreamChunk` 是**原始协议**：

```ts
export type StreamChunk =
  | { type: 'block-start'; index: number; blockType: ContentBlockType }
  | { type: 'text-delta' | 'reasoning-delta'; index: number; text: string }
  | { type: 'tool-call-delta'; index: number; id: ToolCallId; name?: string; argumentsDelta: string }
  | { type: 'block-end'; index: number; block: ContentBlock }
  | { type: 'usage'; usage: TokenUsage }
  | { type: 'finish'; reason: FinishReason; replayState?: ReplayEnvelope }
```

`index` 关联交错 delta，`block-end` 自带组装好的块——**适配器只需发格式正确的 chunk，块重组不是它的职责**（`BlockAssembler` 统一处理）。usage 在 finish 之前发，之后什么都不许发。

`abstract class LlmAdapter` **唯一必须实现的是 `stream()`**。`ctx.llm.registerAdapter(providers[], adapter)` 原子注册多路由（重复路由整批失败）。`listModels()` 只是**建议性目录，不是路由白名单**——未列出的 model id 照样能调。

`prepareCall()` 返回 `PreparedLlmCall`，两条关键约束：**只能 dispatch 一次**（`INVALID_PREPARED_CALL`），且 `options` 的 call-config 必须等于 `config`——使"物化的默认值"与"实际发送的请求"不能漂移，也防止 HMR/设置切换把一代能力嫁接到另一代端点。`agentDefaults` 记录哪些字段是 adapter 补的，循环下一步用 `requestProposal()` 剥掉重物化。

`llm/stream` waterfall 的 **adapter 查找发生在终末 continuation**，所以监听者可短路调用或改路由；`adapterStream()` 把"选 adapter/派发/建 iterator/迭代失败"统一折叠为**一个终末错误 chunk**（消费者不见抛出异常）。`forAdapter()` 在派发前剥掉属于其他 adapter 的 `replayState`。

**DeepSeek 实现**：默认 base URL 是 **Anthropic Messages 兼容端点** `https://api.deepseek.com/anthropic`，POST `/messages`，带 `anthropic-version: 2023-06-01`、按需 beta（`messages_files`、`messages_tool_changes`）、`x-deepseek-harness-user-id/session-id`。块翻译 `text`/`thinking`→`reasoning`/`tool_use`→`tool-call`；usage 映射时**必须减出缓存命中**——DeepSeek 的 `prompt_tokens` 把 `cache_read_input_tokens` 折进总数，而统一 `TokenUsage` 要求各计数互斥。文件走 Files API 拿 fileId、失败回退 inline；`replay.ts` 保存 `thinking.signature` 保证多轮 reasoning 可重放。

---

## 六、安全与信任

### 6.1 沙箱

三种模式只管**文件效果**：`read-only` / `workspace-write` / `danger-full-access`（后者不调用 `ctx.sandbox`）。enforcement 完整度以 `full | partial` 作为**事实**上报，消费者可拒绝或向用户暴露差异。

逐平台"先平台、后探针"选择链：

| 平台 | 机制 | 要点 |
|---|---|---|
| Linux | `bwrap` 优先 → **Landlock** 回退 | bwrap = 只读宿主根 + 全新 `/dev` + `--unshare-pid`（防 procfs magic link 绕过挂载） |
| macOS | **Seatbelt** SBPL | allow-default + `(deny file-write*)` + 规范化白名单（Seatbelt 按真实路径匹配，`/tmp` 即 `/private/tmp`） |
| Windows | **ACL 受限令牌 + capability SID** | 每 workspace 确定性写 SID，每 session 随机 temp SID；每次新建 provider 换新 temp 路径，**崩溃残留不会授权恢复的会话**；报告 `partial`（硬链接别名、读不受限） |

平台无 runner → `SANDBOX_UNAVAILABLE`，**拒绝以无约束方式执行**。被拒后模型可用 `sandbox_permissions`（阶梯表，执行期校验、绝不写进工具 schema 枚举）重试**同一调用一次**，需人工批准且只对该调用生效。

### 6.2 审批与权限预设

`ctx.approval.request()` 只回答一个问题："这个具体动作能否继续"。结果是**封闭四值** `allowed-once | rejected | cancelled | unavailable`，**只有 `allowed-once` 放行**；缺失/抛错/不合规应答者一律降级 `unavailable`（fail-closed）。会话级策略 `ask`/`never`（`never` 在服务内部返回 rejected，后注册的 `prepend` 答案者绕不过），策略走 `approval/policy` 日志事件可重放。

`approval/asked` + `approval/decided` 是**只入日志、不进模型上下文**的审计对；请求故意不带工具参数，靠 `callId` 关联已流式展示的调用，避免二次渲染漂移。

`ctx.permissionPresets` 把两个正交旋钮（`sandbox/mode` + `approval/policy`）打包成命名预设，默认 `workspace-write`（+ask）与 `danger-full-access`（+never）。`SAFETY.md` 明确：沙箱与审批只**降低**风险、不保证隔离，不得作为唯一安全控制。

### 6.3 原生层的最小边界

`@deepseek-ai/node-addon-system`（C11，按平台拆 optional deps，**消费者永不编译**）只做两件事：

1. **`landlock-run`**——298 行 `main.c`，只依赖 libc，自带 Landlock UAPI 定义以摆脱工具链头文件版本；规则集在建号后跨 `execve` 继承；**无法创建或内核不强制时非零退出且不 exec**。
2. **`flock`**——`tryLockExclusive(fd)`，非阻塞 `LOCK_EX|LOCK_NB` 的异步 Node-API 绑定，供 JSONL 会话做单写者锁（Windows 用 koffi 信号量替代）。

把安全与竞态敏感的最少代码下沉到可审计的原始边界，是这套设计里很清醒的一笔。

---

## 七、能力生态

统一范式仍是"契约 + 可换 provider + 唯一 tool 拥有模型可见面"。按关注点分组：

**执行世界**：`ctx.subprocess`（唯一进程入口，跨消费者重载存活）→ `ctx.shell`（命令语义，显式 `resolve(request): Spec` 两段式，默认值不得藏在 `run()` 里）→ `ctx.sandbox`（文件效果限制）→ `ctx.fs` / `ctx.terminals` / `ctx.ssh` 是同一世界的其它入口。**同一执行世界**原则：把 fs/subprocess 指向远程沙箱，Bash、PTY、LSP 一并搬过去。持久终端由创建它的**精确 Agent 对象** fence（`FOREIGN_SESSION`），进程内生命周期、重启即失。

**模型能力面**：`web`（搜索 Exa/Perplexity/DeepSeek，抓取 HTTP/API）、`browser-use` / `computer-use`（独占命名 provider 注册面）、`lsp`（provider 只注册**能力**，`tool-lsp` 单独拥有模型可见名字/schema）、`document`（LibreOffice → WASM 回退）、`deliverables`（`present` + git 快照变更摘要）。共同规律：**provider 换实现不改模型可见面**。

**MCP**：**没有 `ctx.mcp`**——每个服务器一个 `mcp-client` 插件，把发现的工具适配成**普通 harness 工具**，因此自动获得取消、权限检查、结果记录、图片附件输出；工具名带服务器名去冲突；`mcp-resources` 在调用者 scope 内共享。

**工作编排**：`jobs`（`<kind>-<uuid>`、按 Agent 会话 fence 所有权、完成走会话内通知而非轮询）→ `subagent`（七种 provider 统一 `startActivation` + capabilities 预校验；本地子 Agent 是可继续持久会话、进程外默认一次性；`delivery:'parent'|'caller'` 区分是否污染父上下文）→ `workflow`（**单一引擎**、脚本即纯 JS 数据 `{script, meta, args}`，`meta` 先 schema 校验**绝不求值脚本只为拿 meta**；误用抛 `fatal: true` 且 combinator 重新抛出，`null` 只留给子 Agent 本身失败；`result` 永不 reject）→ `goal`(目标只记状态不调度) / `schedule` / `plan`(引导而非限制) / `todo`。

**上下文经济**：`context`（注入以 **user 角色持久消息**落地，故可重放可压缩）→ `spill`（超大文本出上下文只留定位符）→ `compaction`（三个 `compaction/*` 事件只入日志；摘要走 `user/message` + `surfaceOp:{op:'replace'}`，是摘要压缩**唯一的 surface 变更**；区域边界保持 tool-call/result 配对）→ `guard`（重复调用提醒 + 期限执行）。

**数据平面**：session 日志 → `sessionProjections` → `storage`（非会话，`storage-json`/`storage-sqlite`）→ `credentials`（配置里只写 `CredentialRef` 名字、运行时解析）→ `settings`（由插件 `Config` schema 派生表单，只暴露 `.volatile()` 字段）→ `otel`（`ctx.otel` 只是**创建独立通道的工厂**，挂载本身不建传输）。

---

## 八、前端与传输

### 8.1 进程拓扑

- **CLI 是唯一入口**：`dsh web` = 启动名为 `web` 的 profile，`port` 由 `!!js ctx.webStartup.port ?? 3080` 提供。通配地址在 load 时被拒绝。
- **Web**：单 Node 进程双半身。`host/webserver` 是纯 `node:http` 载体，**只认路由不做安全或业务判断**；`bundle/web-app/src/index.ts` 解析前端 dist、占住 fallback、打印带一次性进程 token 的 URL、等 readiness（Loader 树 settle + required 审计通过）后才输出。
- **Desktop**：Electron 以 `ELECTRON_RUN_AS_NODE=1` 拉起私有 `desktop-host` 跑 `runProfile({profile:'desktop', port:0})`（端口 0 由 OS 分配，不与 3080 冲突），在 `dsh-app://` 自定义协议下转发到已认证 Host，并通过 Node IPC 回送 boot injections / ready / shutdown。与 CLI **共享 `$DSH_HOME` 数据但不共享包、插件激活与 lockfile**。

### 8.2 传输

四层：`remotes → gateway → connection → webserver`。

- 直连 RPC：`POST /api/<namespace>/<method>`，body 只有 `{ args }`；Host 侧按**生成的 InvocationDescriptor** 严格校验字段、codec 解码、lookup 还原资源、非 owner Peer 走 `remoteAccess.decide()`。
- **流式用 WebSocket 而非 SSE**：`/api/remote.mux` 一条物理 socket 复用多条逻辑流，每条带上行 codec；Host 每 2s Ping 穿透空闲中间设备。**SSE 只用于 HMR**。
- 认证栅栏：启动 token 仅在 `GET /` 接受一次，换 authority 绑定的 HttpOnly Cookie（`SameSite=Strict`）；每请求校验 Host 必须回环/bind IP/`trustedHosts`、`sec-fetch-site: cross-site` → 403，每个请求代表一个 `Peer`。
- **重连分离物理与逻辑**：`$events` 首帧 `ready` 到达后才发事件（保证 baseline 不抢跑）；断线后物理 socket 退避重建（500ms→10s + 抖动），每条 `RemoteStream` 自行重开逻辑源；耐久日志按 seq 区间校验后整窗替换，**普通转发事件不重放**。

### 8.3 插件化 UI

React 18 + Cordis + **非 ESM 模块表**：Host 增量扫描声明 `dsh.client`（`platform:'web'`）的包，组装 `WebBootGraph{entries,batches,rev,release}` 注入 `__DSH_BOOT__`；浏览器侧是惰性 CommonJS 表（加载只注册 factory，实体化才同步 `require`），bundle 走 `GET /plugins/??<pkg>/client.js&rev=<rev>`（combo ≤3KiB，revision 冲突丢 404 而非给旧字节）。共享模块表 `PLATFORM_MODULES` = React / ReactDOM / Cordis / zod / TanStack Virtual / client-store / ui-slots / ui-primitives / ui-dockkit。

两段式启动：模块段采纳预加载 bootstrap 批 → 插件段挂 Loader、实例化每个 entry、**全部 settle 后审计**（任一 import 失败/缺服务/非 active 即聚合抛错）→ `ui-renderer.mount()` 水合无框架启动页并在下一帧前切到 React。

UI 三件套：

1. **Slots**（`ui-slots` + `ui-renderer` 唯一的 `useSyncExternalStore` 绑定）：`SlotMap` 声明合并 key + cardinality（single/list/keyed/chain）+ scope；`root` 是唯一内置 key。组件只收推导 props，**永远拿不到 `ctx`**。
2. **Conversation 折叠**：`ConversationNodeDefinition.match(event)` 只提取稳定 `(kind,id)`，`start/update` 产出确定性 State，`buildViewNode` 产出快照。append 路径 = D 个定义各匹配一次 + O(1) 查找，**禁止遍历事件窗口**。
3. **Keyed 渲染**：各目标包注册 `ctx.slots.register({name:'conversation.chat.node', key}, View)` 按 `node.kind` 分发。用 `assistant/live-chunk`（仅客户端）与耐久 `assistant/message` 内嵌 stream **双路还原**，使重连与分页历史结果一致。

**禁止特性包互相 runtime import**——跨包只走注入服务或 Slots，这是 57 个 UI 包可独立装卸的前提。

样式：`ui-theme` 独占 `--dsw-*` 静态标度与语义别名，特性包只用 `--dsw-alias-*`，**禁止字面色值与组件内主题选择器**；规格测试会拒绝 elevation 与 border 叠加。

### 8.4 SDK 嵌入

不走 HTTP，而是把 dsh 当子进程，用**换行分隔的 JSON-RPC 2.0 over stdio**：客户端→服务端 7 个方法（initialize / session.prompt / resume / wait / working-directory get|set / shutdown），服务端→客户端 4 个通知（session.event / session.status / subagent.started|finished）。`session/prompt` 的返回只是**耐久入队回执**，真正回答要等 `session.event` 中 status 变 idle。stdout 只允许协议帧，故不能挂 stdout logger。

Python 侧 `sdk-runtime` 是平台 wheel，把闭包依赖树打成**原生可执行文件**（附 `-rg` sidecar 与 macOS `-spawn-helper`），用户无需系统 Node.js；同一 wheel 也带 `dsh web` 与前端资源。SDK 强制显式 `DSH_HOME`，**从不静默读 `~/.dsh`**。

---

## 九、Typert：让 Client 以类型化方法调用 Host

构建期把包的**公开 TypeScript 声明**分析成"与编译器无关的模型"（保留声明身份、泛型应用、显式继承、条件/映射类型、源码 JSDoc，剔除构造器/静态/非公开成员），产出两样东西：① 可执行的 **Zod schema 工厂**；② **Remote 调用描述符**。

运行时 `ctx.typert` 注册表保存这些工件与 live Zod schema，Loader 组合时自动注册。于是客户端不需要任何手写 wire 代码就能以带类型方法调用 Host 能力，**两端按同一份生成 schema 校验**，流式方法用 `RemoteStream` 表达；不支持的结构**直接构建失败**（`TypertEmitError`）而不是悄悄弱化类型。

同一机制也驱动仓库文档生成（`scripts/gen-cordis-catalog.ts`）——**文档与代码同源**，这正是那 99 个 `ctx.*` 服务能保持可发现的原因。

---

## 十、工程治理

- **覆盖率门禁按文件 100%**（`test:coverage`）；未覆盖行通常被判定为死代码。
- **几十个 `verify-*` 静态门禁**：`verify-application-entrypoints`（禁止绕过 `dsh` 的应用入口）、`verify-cordis-config`（裸插件必须在解析清单 dependencies 内）、`verify-no-unknown-casts`、`verify-export-jsdoc`、`verify-client-ui-i18n`（拒绝 UI 硬编码文案）、`verify-doc-budgets`、`verify-mermaid`、`verify-translation-pairing`。
- **快照 = 录制会话回放**：`snapshots/` 保存用户输入 + 模型回放 + 持久化结果预期，driver 全部走真实 `dsh` 进程（headless / sdk / acp / web 四条车道）；Web 车道用 Chromium 比较会话驱动输出与纯 UI 输出，CI 强制只读 replay。
- **测试只解析源码**：用 `vite-tsconfig-paths` 指向 `tsconfig.base.json`，裸导入解析到 `src`，**绝不解析到 `lib/`**——否则陈旧产物会加载第二份模块单例。
- **双语文档强制配对**：1,949 份 `.zh.md` + 1,949 份 `.i18n.yaml`，pre-commit 校验。
- **Agent Notes 决策留痕**：2,546 份笔记记录设计动机，归档即冻结、不再作为当前权威。
- **pnpm 依赖脚本默认拒绝**（`strictDepBuilds`），只放行 esbuild / lefthook / node-pty。

更值得注意的一点：**这份仓库明显由 AI Agent 大量参与开发**——`.agents/skills/` 有 19 个自用技能（含 `dsh-pre-push-checks`、`dsh-code-review`），AGENTS.md 里的规则写法（"never default to the full suite"、"report only commands run"）是典型的 agent 协作约定。它本身就是"给 agent 用的 agent 宿主"，并用 agent 来开发自己。

---

## 十一、可复用性评估

**值得直接借用的**

1. **服务缝三件套**作为能力扩展的唯一范式：替换 provider 即替换产品行为，无需 fork。
2. **空根 + 有序 patch** 的组装算式：让"定制"退化成 diff，`--dump-config` 与真实启动同源不可漂移。
3. **模型可见 ⟺ 已记录**：把可回放性做成硬约束，UI 全量降级为投影，崩溃恢复与 fork 因此免费。
4. **waterfall + 单调守卫** 双层策略：前者可改写调用，后者只能 deny 或弃权且**顺序不可重排**——审批与限流因此可组合而不可绕过。
5. **fail-closed 封闭结果集**：审批、沙箱、后端缺失一律拒绝而非降级。
6. **"一次 attempt 一次结算"** 与 **`ignorable` 默认 required**：宁可过度拒绝，也不静默续一个残缺会话。

**需要谨慎的**

1. **心智负担重**：343 包、99 服务、多层 patch，新人定位成本高；官方靠生成式能力图 + 模块图 + Typert 文档同源缓解，但这是**用工具补偿架构复杂度**。
2. **声明合并 + Proxy Context** 对调试与 IDE 不友好，类型错误常落在生成代码里。
3. **Windows 沙箱仅 `partial`**，跨平台安全保证不对称；Windows 侧无原生 addon。
4. **pre-stable**：官方明示会破坏兼容，靠逐级迁移链兜底，但迁移链本身也是维护成本。
5. **`sdk-minimal` 是唯一不依赖 base 的独立树**，是刻意保留的抽象泄漏，说明"统一组合"在极简场景下会失真。
6. **UI 层 57 个包 + 禁止互相 import** 的纪律很强，代价是任何跨包交互都要先设计一个 slot 或服务。

---

## 附：关键数字

| 指标 | 数值 |
|---|---|
| 包数 / 包组 | 343 / 58 |
| `src` 源码行 | ≈ 88k（TS/TSX） |
| `ctx.*` 服务 | 99 |
| 工具包 | 73 |
| base bundle 插件条目 | 96 |
| 客户端 `ui-*` 包 | 57 |
| 会话格式版本 | v4（v0→v4 逐级迁移，代际共存） |
| 文档 | 4,519 份 `.md`（含 1,949 中文译稿）、2,546 份 Agent Note |
| 引擎要求 | Node `^22.19 \|\| >=24`，pnpm 11 |
