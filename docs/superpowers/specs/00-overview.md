# dsh-lite：TypeScript 智能体内核设计总纲

- 日期：2026-12-08
- 状态：设计定稿，待实现
- 目标：用 **Node + TypeScript + React + Vite 8** 从零实现一个 AI 智能体（agent harness），**内核自写**，结构严格对照 [DeepSeek Harness](D:\4-MyProject\dsh) 设计
- 目的：**学习与研究**——通过亲手实现一遍，彻底理解 dsh 的核心机制

---

## 一、已确认的决策

| 决策点 | 结论 | 理由 |
|---|---|---|
| 与 dsh 的关系 | **纯自研内核**，不依赖 dsh 的运行时 | 自己写才能看清每一步 |
| 用途 | **学习/研究原型** | 完整实现机制，不砍功能 |
| 架构路线 | **方案 A：事件溯源为主轴** | 会话日志是唯一真源，最能体现 dsh 的核心设计 |
| 插件机制 | **完整复现 Cordis 语义** | Context/Service/Fiber/effect/五种事件全部自写 |
| 内核实现 | **壳子自写，严格对照 dsh 结构** | 目录、分层、命名对齐 dsh，便于边写边读源码 |
| 技术栈 | Node + TypeScript + React + Vite 8 | 与 dsh 同栈，可直接对照 |
| 语言 | TypeScript（strict） | 类型系统是理解 dsh 的关键工具 |

### 环境现状

- Node：`v24.14.1`（dsh 要求 `^22.19 || >=24`，满足）
- npm：`11.11.0`
- 工作目录：`D:\4-MyProject\deepseek-harness\newagent`

---

## 二、可学习性设计原则

这四条贯穿全部模块，是本次设计区别于"普通 Todo 应用"的关键。

### 原则 1：注释标注 dsh 对应源码位置

每个关键实现旁边写清楚它对应 dsh 的哪个文件：

```ts
// 对应 dsh: vendor/cordis/src/fiber.ts:418 effect()
// dsh 语义：execute() 必须返回 disposer；卸载时逆序执行；支持异步；幂等
```

读自己的代码时，能随时回到 dsh 原文对照。**这是本项目最重要的学习设施。**

### 原则 2：每个机制配一张时序图

用 Mermaid 画在模块设计文档里，而不是只在代码注释中暗示。

### 原则 3：每个模块都有"刻意简化"声明

自写内核不可能 100% 复刻。**每个模块开头必须列出"本实现简化了什么"**，避免你以为自己已经理解全部。

### 原则 4：用日志印证理解

实现完成后，用一次真实运行的完整事件日志逐条对照设计文档。**日志能证明你理解对不对**，而不是"代码跑通了"就算懂。

---

## 三、与 dsh 的取舍对照

### 3.1 保留（核心学习价值）

| dsh 设计 | 保留方式 |
|---|---|
| Context 是服务容器 | 自写 Context，但不使用 Proxy（见 3.2） |
| Service 构造即注册 | 保留，注册即 effect |
| Fiber 六态 + 依赖驱动 | 保留六态；inject 持续跟踪依赖可用性 |
| `ctx.effect()` 可逆副作用 | 完整保留（同步/异步/生成器三种形态） |
| 五种事件派发 | emit / parallel / serial / bail / waterfall 全部实现 |
| 空根 + 有序 patch 装配 | 保留，`cordis.yaml` + 多层 patch |
| 会话日志为唯一真源 | 保留，`deriveMessages()` 从日志投影 |
| turn/step 两层循环 | 保留 |
| 工具八段流水线 | 保留，含 waterfall 与单调守卫两层 |
| 审批封闭四值 | 保留 fail-closed |
| 沙箱改写 argv | 保留三模式 |

### 3.2 刻意简化（须在文档中明示）

| dsh 设计 | 本实现 | 简化理由 |
|---|---|---|
| `Context` 是 Proxy | 普通 class + 显式 `resolve()` | Python/TS 都难安全复刻 Proxy 陷阱；显式解析反而更易调试 |
| `isolate` realm 机制 | **保留概念，简化实现**：scope 用对象身份作 key，不做完整 realm 树 | 隔离本身可讲清，完整 realm 树是工程细节 |
| 持久化代际迁移链 v0→v4 | 单一 `v1` 格式 | 学习重点是"只追加 + 可回放"，多版本迁移是运维问题 |
| zstd 多帧压缩 | 纯文本 JSONL | 压缩掩盖了日志本身，学习时反而碍事 |
| 沙箱三平台后端 | 只实现 Linux(bwrap) + 受限回退 + 无沙箱 | macOS/Windows 后端是平台适配工作量 |
| 客户端插件图（57 个 ui-*） | 单前端应用，不做插件化 UI | UI 插件化是分发问题，非智能体内核问题 |
| 类型图 Typert | 不做 | 它是"免手写 RPC"的工程技巧，与内核无关 |

---

## 四、模块清单

共 **11 个模块**。每个模块有独立设计文档，链接在下方。

| # | 模块 | 目录 | 服务 | 文档 |
|---|---|---|---|---|
| 1 | 内核 | `src/kernel/` | 无（基础设施） | [01-kernel.md](./01-kernel.md) |
| 2 | 配置装配 | `src/config/` | `ctx.boot` | [02-config.md](./02-config.md) |
| 3 | 会话日志 | `src/session/` | `ctx.sessions` | [03-session.md](./03-session.md) |
| 4 | LLM 适配 | `src/llm/` | `ctx.llm` | [04-llm.md](./04-llm.md) |
| 5 | 提示词 | `src/prompt/` | `ctx.systemPrompt` | [05-prompt.md](./05-prompt.md) |
| 6 | 工具 | `src/tools/` | `ctx.tools` | [06-tools.md](./06-tools.md) |
| 7 | 智能体 | `src/agent/` | `ctx.agents` | [07-agent.md](./07-agent.md) |
| 8 | 沙箱 | `src/sandbox/` | `ctx.sandbox` | [08-sandbox.md](./08-sandbox.md) |
| 9 | 审批 | `src/approval/` | `ctx.approval` | [09-approval.md](./09-approval.md) |
| 10 | 文件系统 | `src/fs/` | `ctx.fs` | [10-fs.md](./10-fs.md) |
| 11 | Web 服务与 UI | `src/server/` + `web/` | `ctx.webServer` | [11-web.md](./11-web.md) |

### 附：两个"薄"服务

这两个服务不单独出详设，因为它们是**基础设施而非机制**，在 dsh 的架构里也只是薄封装：

| 服务 | 目录 | 职责 | 为何不单独出详设 |
|---|---|---|---|
| `ctx.subprocess` | `src/subprocess/` | 唯一的进程入口：spawn、信号、超时、输出收集 | 只是 `child_process` 的受控封装，无自身设计逻辑 |
| `ctx.shell` | `src/shell/` | 命令语义：`resolve(request) → Spec`，再交给 subprocess 或 sandbox | 关键设计（沙箱交接）已在模块 08 说明 |

**但它们有一个必须守住的约束**：所有执行都必须经过 `ctx.subprocess`。任何插件绕过它直接 `child_process.spawn`，沙箱就形同虚设（见模块 08 第 4.2 节）。

`ctx.shell` 的 `resolve(request): Spec` 两段式值得单独记住：**默认值必须是显式解析的一步，不能藏在 `run()` 里的 `?? default`**。这是 dsh 的明确约定——隐式默认会让"实际执行的命令"与"记录的命令"不一致。

---

## 五、依赖方向

**这是整个设计的地基：依赖只能向下。**

```
┌──────────────────────────────────────────┐
│ web/        React + Vite 8（浏览器）      │
├──────────────────────────────────────────┤
│ src/server/  Fastify/原生 http + SSE      │
├──────────────────────────────────────────┤
│ src/agent/  src/tools/  src/session/      │
│ src/llm/    src/sandbox/ src/approval/    │
│ src/fs/     src/prompt/  src/config/      │
│ src/subprocess/  src/shell/  （薄封装）    │
├──────────────────────────────────────────┤
│ src/kernel/  Context·Service·Fiber·Event  │
└──────────────────────────────────────────┘
```

- `kernel` **不能 import 任何业务模块**。它只认 `string` 服务名与结构类型。
- 业务模块之间**不能直接 import**，只能通过 `ctx.<service>` 取用。
- `web/` 只能通过 HTTP/SSE 访问后端，**不共享任何 TS 类型以外的运行时**。

这条约束让「agent 循环可替换」成为事实，而不是口号。

---

## 六、总体数据流

```
用户输入
   │
   ▼ POST /api/prompt
server  ──► ctx.agents.get(id).send(text)
                  │
                  ▼
             TurnLoop.turn()
                  │
      ┌───────────┴────────────┐
      │ 1. append('turn/start')│  ← 会话日志：第一步就落盘
      │ 2. preStep()           │  ← agent/pre-step waterfall（可 reject/enter）
      │ 3. append('step/start')│
      │ 4. request()           │  ← ctx.llm.prepareCall() + 流式
      │ 5. append('assistant/message')
      │ 6. runCalls()          │  ← ctx.tools 流水线
      │ 7. append('tool/result')
      │ 8. append('step/end')  │
      └───────────┬────────────┘
                  ▼
      SSE 推到浏览器 ← 全部来自 session/event
                  ▼
             React 渲染
```

**关键：浏览器收到的不是"后端算好的 UI 状态"，而是原始事件流本身。** 前端自己折叠成对话视图。这保证了"模型看到什么"与"用户看到什么"同源。

---

## 七、里程碑

按依赖顺序实现，每一步都可独立验证。

| 里程碑 | 内容 | 可验证的标准 |
|---|---|---|
| M1 | kernel（Context/Service/Fiber/effect/事件） | 插件能挂载、卸载，注册逆序回滚 |
| M2 | config（cordis.yaml + patch 层叠） | `--dump-config` 输出与启动一致 |
| M3 | session（日志 + `deriveMessages`） | 手工写事件，能推导出正确历史 |
| M4 | llm（适配器 + 流式 chunk） | 对着 DeepSeek API 跑通一次完整请求 |
| M5 | tools（注册表 + 流水线） | 工具能被调用，水槽顺序正确 |
| M6 | agent（TurnLoop） | 一次 turn 完整跑通 |
| M7 | sandbox + approval + fs | 危险命令被拒、审批通过后执行 |
| M8 | prompt（系统提示组装） | system 提示作为节点 0 出现 |
| M9 | server + web | 浏览器能对话、看到工具卡片 |

---

## 八、术语对照

| 中文 | 代码 | dsh 对应 |
|---|---|---|
| 上下文 | `Context` | `Context` |
| 服务 | `Service` | `Service` |
| 纤维 / 插件实例 | `Fiber` | `Fiber` |
| 副作用 | `Effect` | `Effect` |
| 轮次 | `turn` | `turn` |
| 步骤 | `step` | `step` |
| 表面 | `Surface` | `Surface` |
| 能力缝 | `seam` | `capability seam` |

---

## 九、下一步

各模块详细设计见同目录 `01-kernel.md` 至 `11-web.md`。

实现计划（任务拆分与顺序）在规格评审通过后由 `writing-plans` 技能生成。
