# EasyAgent（pyagent）主子 Agent 设计参考：DeepSeek Harness 的 Subagent 体系拆解与实现蓝图

> 日期：2026-12-31
> 参考源码：`D:\4-MyProject\dsh`（下文路径均相对该目录）
> 目标项目：`D:\4-MyProject\deepseek-harness\EasyAgent\pyagent`

---

## 0. 结论先行

**EasyAgent（pyagent）目前没有主子 Agent（subagent）设计。**

证据（扫描 `pyagent/src/pyagent` 全部 `*.py`）：

| 检查项 | 结果 |
|---|---|
| `subagent` / 委派工具 / `ctx.subagents` 服务 | **不存在**（只在 `prompt/types.py` 预留了两个顺序常量 `TOOL_SUBAGENT = 1300`、`SUBAGENT_DELEGATION = 120`） |
| `CreateAgentOptions.parent_agent` | 字段存在（`agent/types.py:78`），但**全仓库无任何地方读取或写入它**，也没有血缘字段（`parentSession` / `origin` / `delegationDepth`） |
| 运行时父子所有权 | 无：`AgentRegistry` 只有 `create/get/remove/all`，没有 owner/child 关系 |
| 回流给父级的机制 | 无：子 agent 的输出没有自动回传通道 |
| 现有的“多智能体” | `agent_profiles.py` 的 A/B 是两个**平级、互相隔离**的顶层 agent（各自 session、各自工具白名单、各自 cwd），**不是主子关系** |

对照 `dsh`：`packages/subagent/` 是一个完整的 subagent 能力家族（9 个包 + 子系统文档 688 行），
核心是「**一个服务、多个 provider、统一 activation 生命周期、持久血缘目录**」。

本文第 1~4 章先拆解 dsh 的设计思路（委派 / 控制 / 血缘树 / 并发 / 摘要回传 / 插件化），
第 5 章给出 pyagent 的落地蓝图（模块、接口、事件、里程碑、验收）。

---

## 1. dsh Subagent 家族的包结构（插件化的容器）

```
packages/subagent/
├── subagent/                    # 能力 seam：ctx.subagents（服务定义 + 管理器）
├── subagent-spawn-in-process/   # provider：全新进程内子 agent（空对话）
├── subagent-fork-in-process/    # provider：继承父级已完成轮次的进程内子 agent
├── subagent-acp/                # provider：外部 ACP 子 agent
├── subagent-codex/              # provider：真实 Codex 子 agent
├── subagent-claude-code/        # provider：真实 Claude Code 子 agent
├── subagent-dsh-sdk/            # provider：另一个 dsh 运行时（SDK）
├── tool-subagent/               # 面向模型的委派工具（subagent / subagent_fork）
└── tool-subagent-control/       # 控制工具：send_message / interrupt_agent / list_agents
```

`ctx.subagents` 本身**只是一张具名 provider 注册表 + 一个统一管理器**。
「怎么创建子 agent」和「子 agent 怎么跑」被拆到独立包里，**加一种新的子 agent 实现不需要改服务**。

关键观察（文档原话）：
> *"仅挂载服务本身不会启用委派。"* —— 服务、provider、面向模型的工具三者分开挂载，任意组合。
> *"一个实例就是一个提供方加一个工具名称。插件镜像提供方生命周期：具名提供方出现时注册工具，
> 提供方离开时释放工具。"* —— `subagent/provider-added` / `subagent/provider-removed` 事件驱动工具注册/注销。

这就是 dsh 的**插件化**：provider 是插件，工具也是插件，服务只是一份契约。

---

## 2. 委派（Delegation）：`startActivation` 是一次“受管理的异步任务”

### 2.1 三个抽象

| 抽象 | 含义 | 关键字段 |
|---|---|---|
| `SubagentActivationSpec` | 一次委派的规格 | `provider` / `label` / `request` / `signal` / `delivery: 'parent' \| 'caller'` |
| `SubagentActivation` | 一次受管理的执行 | `childId` / `messageId?` / `result: Promise<SubagentResult>` / `dispose()` |
| `SubagentResult` | 终态结果 | `output`（最后一个非空 assistant 消息）/ `structured?` / `diagnostic?` / `stopReason` |

`stopReason` 是封闭并集：`completed | aborted | error | max-tokens | refusal`，
与 agent-loop 的 `turn/end` 词表对齐（`completed / aborted / error / max-tokens` + 委派特有的 `refusal`）。

文档里最反直觉、也最值得学的一点（`packages/subagent/tool-subagent/README.zh.md`）：

> 委派工具**立即返回** `started subagent <childId>`，**不等待结果**；
> 子 agent 在后台工作，完成后由运行时把**完成通知**注入父级上下文。

也就是说：**模型调一次工具 = 创建一次后台执行 + 拿到 childId，结果稍后以一条用户消息回到父级**。
`delivery` 区分两种投递：
- `delivery: 'parent'` → 运行时完成后向父级发通知（模型自主编排，默认用法）；
- `delivery: 'caller'` → 只把 `result` 交给调用方（workflow / 程序化调用，不发父级通知）。

### 2.2 两个进程内 provider 的差别

| provider | 初始内容 | 是否继承父级对话 | 能否继续消息 |
|---|---|---|---|
| `spawn` | 全新空对话 | 否（`inheritsParentContext = false`） | 是（本地子级可继续/冷恢复） |
| `fork` | 父级日志中**最后一个 `turn/end` 之前**的已配平前缀 | 是（但**看不到进行中的轮次**） | 是 |
| `acp` / `codex` / `claude-code` / `dsh-sdk` | 外部运行时自己的会话 | 由外部协议决定 | 否（一次性执行） |

`fork` 的种子截取逻辑只有 7 行（`subagent-fork-in-process/src/index.ts`）——
说明「继承上下文」的本质就是**给子会话一个 `seed`，并限定为父日志已配平的前缀**：

```ts
function completedTurnPrefix(parent: Agent): SessionEvent[] {
  const events = parent.session.snapshotEvents()
  const lastEnd = events.findLast(e => e.type === 'turn/end')
  if (lastEnd === undefined) return []
  return events.slice(0, lastEnd.seq + 1)   // seq === 数组下标
}
```

### 2.3 委派工具有多“薄”

`tool-subagent` 只是 provider 的镜像 + 一个薄适配器：
- 工具名 `toolName` 可配（默认 `subagent`，fork 场景常配 `subagent_fork`），**每个实例必须不同**；
- 工具描述随 `provider.inheritsParentContext` 变化（“它看不到这段对话” vs “它看不到进行中的轮次”），
  **不骗模型**，所以模型不会复述或省略不存在的上下文；
- 规范工具结果只是 `{ kind: 'activation', subagentId }`，**不含 Promise、不含最终输出**；
- `maxDepth` 在工具里**仍然可见**，但每次委派时由运行时检查调用 agent 的当前深度，超限返回出错的工具结果（
  “工具保持可见，运行时策略负责拒绝”，避免隐藏工具导致模型瞎猜）。

---

## 3. 控制（Control）：相邻关系 + 中断 + 列表

`packages/subagent/tool-subagent-control/` 提供三个全局工具：

| 工具 | 作用 | 权限规则 |
|---|---|---|
| `send_message(agent_id, message)` | 向相邻 agent 发消息（运行中→Steer 到最近 step；空闲→启动新轮次；不在线→冷恢复） | **只允许相邻**：任一声明者 → 直接可继续子级；有驻留可继续 activation 的子级 → 自己的直接父级；同级/更深后代不行 |
| `interrupt_agent(agent_id)` | 停止子级当前轮次，保留 inbox 与后代 | 只接受自己的后代（自身、同级、陈旧/非祖先调用方会得到出错结果） |
| `list_agents()` | 列出调用方下方可继续子级（`children` 默认 / `descendants` 递归；状态 `running`/`inactive`） | 从父级目录 projection 读，**不打开子级日志** |

几个细节：

- **`send_message` 是异步的**：接受时只返回 `messageId`，绝不返回回复；
  回复是对方另一次 `send_message`（方向对等——子级也能给父级发，父级 id 写在子级初始任务里）。
- 消息一律带前缀 `Agent <sender-id> sent a message:`，并记录
  `source = { kind: 'agent-message', form: 'relay', senderSessionId }`，
  这个 source **只做归属展示，绝不被当作权限**。
- 中断是**保留语义**的：`interrupt` 只砍当前轮次，队列里没被领取的输入、后代、后续消息都还在；
  外部执行（ACP/Codex…）则永久停止，不能接收后续消息。
- 权限的“权威”来自**在线血缘检查**（`isOwnedBy` / 记录的血缘），而不是调用方自报的 id。

---

## 4. 其余五点

### 4.1 血缘树（Lineage）

两条互相独立、都持久的线：

| 线 | 存在哪 | 字段 |
|---|---|---|
| **运行期所有权** | 内存（agent registry） | 子 agent 的 `parentAgent` 引用；`isOwnedBy(id, owner)` |
| **持久血缘** | 子会话 header / 目录事件 | `parentSession`（直接父会话 id）、`origin: 'subagent'`（或 `'fork'`）、`delegationDepth`、`isSeeded` |

- **深度单调**：`delegationDepthOf(agent)` 取 `max(session.header.delegationDepth ?? 0, options.subagentDepth ?? 0)`，
  即**持久值只能加深、不能降低**——恢复后的子 agent 不能装作自己是顶层 agent。
- **目录（catalog）是父级拥有的**：父级会话日志里追加 `subagent/catalog` 事实（仅记日志、不进模型历史），
  记录每个直接子级的 `childId / childCreatedAt / label / mode`（continuable / one-shot / external / unknown）。
  子级在**自己的** session 里追加 `subagent/descriptor`（版本化，含 provider、label、可恢复的组合）。
  两个方向各写各的，**没有中央数据库**，靠各自的日志投影恢复。
- **发现是“读目录”而不是“读子会话”**：`listChildren(parentSessionId)` 只看父级 projection；
  `listDescendants` 按前序递归读可达子级目录，每个目录只观察一次；
  **找不到的可达分支只产生诊断，不加载/恢复任何 agent**。
- `origin` 与 `fork` 共享 `parentSession` 字段，但归档准入时**只看 `origin === 'subagent'`**，
  避免把 fork 出来的普通会话误当子代理去停。

### 4.2 并发（Concurrency）

三层并发限制/排队，各管一头：

| 层 | 限制 | 语义 |
|---|---|---|
| 深度 | `maxDepth`（默认 `1`，可设 `provider-managed`） | 绝对委派深度上限；`0` 禁止委派；子级深度 = 父级 + 1；每次委派时**重新**读当前深度 |
| 活跃数 | `maxActiveSubagents`（默认 `8`） | 每棵 **activation 树** 共享一个 `ActivationPool`（顶层父级建池，后代继承）；**先占名额、后让出执行**；名额用完以 `ACTIVATION_LIMIT_REACHED` 拒绝，**不排队**（避免父级等自己占的名额）；根父级不占名额 |
| 幂等串行化 | `ChildLock` | 同一个持久 childId 上的 **投放 / 释放 / dispose 串行化**（Promise 链），避免同一子级并发写冲突 |

并发编排模型是「**并行发起 + 后台执行 + 完成后通知**」：
- 指导文（`tool-subagent` 的 section）明确告诉模型：*"Start independent delegations together in one assistant message and continue useful work while they run."*
- 同一消息里多次调用 `subagent` 会并行启动多个 activation；父级继续干别的，通知到达时（idle 时入 queue、忙时 Steer 进下一步）再汇总。
- `ActivationPool` 的计数包括“等待后代、有待处理 inbox、正在停止”的激活；子级自然结算后才释放。

### 4.3 摘要回传（结果回传）

关键：**回传的不是子级的完整 transcript，而是“最后一条非空 assistant 消息 + 结构化结果 + 诊断”**。

`subagent/assistant-output.ts::finalAssistantOutput(events)` 的选法：

1. 取最后一次**非空**的 `assistant/message` 的 content（空 content 消息——如只有 usage 的 max-tokens 消息——跳过）；
2. 没有这样的消息时，用累计的 assistant text 流；
3. 都没有则空数组。

终态时（`manager.notifySettlement` + `continuation-messages.createSettlementMessage`）构造一条注入给父级的
**用户角色状态通知**，包含四段：

```
Background subagent <id> finished and will do no further work unless you send it more.
Its closing message:
<子级最终输出的文本块>
Structured result: <JSON>          # 若请求了 outputSchema
<diagnostic>                        # 若失败，提供方写的安全诊断
```

- 通知的 `source` 是 `{ kind: 'subagent-settled', form: 'notice', summary, senderSessionId }`，
  与 `agent-message`（模型自己发的）**刻意区分**——不能把运行时的通知记成子级“说过的话”；
- 推理/图片等非文本块被排除；子级什么都没说时写 `It left no closing message.`；
- 通知只发给**直接父级**（`delivery: 'parent'`），且父级忙时 Steer、空闲时 queue，保证能驱动父级产生最终回答；
- 父级侧只追加这条消息，**不会让 KV Cache 前缀失效**（追加在可复用前缀之后）；
- `list_agents` / 目录只记住“有我一个子级”，**状态**（running/inactive）来自在线注册表，而非日志。

### 4.4 插件化（Provider 契约）

`SubagentProvider` 契约极简——只有能力声明 + 一个准备/启动方法：

```ts
interface SubagentCapabilities {
  readonly agentOptions: boolean   // 支持子级 provider/model/reasoningEffort/maxTokens 覆盖
  readonly agentPreset: boolean    // 支持独立 preset（只有 spawn 支持）
  readonly outputSchema: boolean   // 支持结构化输出
  readonly depthLimit: boolean     // 支持 maxDepth
}
interface SubagentProvider {
  readonly name: string
  readonly capabilities: SubagentCapabilities
  readonly inheritsParentContext: boolean   // 决定工具措辞
  prepareContinuable?(req): Promise<ContinuableCreateSpec>  // 本地 provider → 返回 seed
  start?(req): Promise<SubagentRun>                          // 外部 provider → 返回一次性执行句柄
}
```

- **一个服务多个 provider**：按名字注册，请求按名字选择；provider 注册/注销发出
  `subagent/provider-added` / `subagent/provider-removed` 事件，工具与配置校验随之挂载/卸载。
- **能力不足在挂载时就报错**（如 provider 不支持 `depthLimit` 却配了数值 `maxDepth` → 加载失败），
  而不是等到第一次委派才失败。
- **本地 vs 外部**：本地 provider 只实现 `prepareContinuable()`（返回 `{}` = 全新，返回 `{seed}` = fork 种子），
  其余生命周期全归管理器；外部 provider 实现 `start()` 返回 `SubagentRun { id, result, dispose }`。
- **外部子级 id** 在运行时全局唯一；与已有 id 冲突 → `DUPLICATE_CHILD` 拒绝。
- 权限在委派边界“**快照**”：子级继承父级当时的 sandbox override，但 approval 策略被**钉死为 `never`**
  （子级不能自己提权）；这些策略事件也写进子级日志，冷恢复时重放而不是重新捕获。

### 4.5 生命周期与容错（值得抄的细节）

- **兑现即发布（fulfillment = publication）**：`startActivation()` 只有在子级已接受任务、且句柄可取消时才返回；
  失败在发布前发生就回滚，**不会留下一个“已宣布存在”的半成品**。
- 子级失败但后续没有成功提交 `turn/end` → 以 `error` 结算；后来成功提交的轮次会**覆盖**这个实时失败。
- **清理失败不覆盖已捕获结果**：`result` 保留执行结果，`dispose()` 才 reject，并标记 teardown 失败。
- 结果在“清理完成 + 通知发出”之后才 resolve；`result` 不会因执行失败而 reject（执行失败是
  `stopReason: 'error'` 这个值），只有基础设施故障才 reject。
- **`fork` 的初始内容是一次性快照**：之后父级再写什么都不影响已创建的子级；
  fork 的首轮如果父级还没完成任何轮次，种子为空，行为等同 spawn。
- **委派工具是“插件镜像 provider 生命周期”**的：provider 消失，工具随之释放，
  不会留下一个指向空气的工具。

---

## 5. 给 pyagent（EasyAgent）的落地蓝图

pyagent 是 Python + `Context/Service/Fiber/effect` 自研内核，已有：`ctx.agents`（AgentRegistry + TurnLoop）、
`ctx.sessions`（事件日志 JSONL + Surface）、`ctx.tools`（八段流水线 + `tools/pre-execute` waterfall）、
`ctx.system_prompt`（段落，已预留 `TOOL_SUBAGENT=1300` / `SUBAGENT_DELEGATION=120`）、`ctx.approval`、
`plan` 包（`plan/mode` 只记日志事件的先例）。

建议新增 **`pyagent/src/pyagent/subagent/`**，与 `plan/` 平级、同一套模式（`types.py` / `service.py` / `plugin.py`）。

### 5.1 模块结构

```
pyagent/src/pyagent/subagent/
├── __init__.py
├── types.py     # SubagentRequest/Result/Activation、事件名、Provider 协议、错误码
├── service.py   # SubagentService（ctx.subagents）：provider 注册表 + 管理器
├── spawn.py     # SpawnProvider（全新子 agent，等价 dsh spawn）
├── fork.py      # ForkProvider（seed = 父日志最后一个 turn/end 前缀，可选）
├── plugin.py    # SubagentPlugin：注册服务、两个委派工具、控制工具、系统提示 guidance
└── (tests)
```

**暂不做**的：ACP / Codex / Claude Code / 外部进程 provider（pyagent 定位是学习原型，
先把进程内 spawn + fork 跑通，外部 provider 留作扩展点）。**跨进程子 agent** 可以后补。

### 5.2 新增数据结构（`types.py`）

```python
@dataclass(frozen=True)
class SubagentRequest:
    prompt: str                       # 交给子级的初始任务（自足）
    label: str = ""                   # 简短标签（目录用）
    cwd: str | None = None            # 省略继承父级
    output_schema: dict | None = None # 可选：结构化输出 JSON Schema（二期）
    max_depth: int | None = None
    agent_options: dict | None = None # provider/model/max_tokens 覆盖
    delivery: Literal["parent", "caller"] = "parent"
    seed: tuple[Any, ...] | None = None   # fork 用：父日志前缀

@dataclass
class SubagentActivation:
    child_id: str
    result: asyncio.Future              # Future[SubagentResult]，不因执行失败而 reject
    dispose: Callable[[], Awaitable[None]]

@dataclass(frozen=True)
class SubagentResult:
    output: tuple[dict, ...]            # 最后一个非空 assistant 消息的 content blocks
    structured: Any = None
    diagnostic: str | None = None
    stop_reason: Literal["completed", "aborted", "error", "max_tokens", "refusal"]
```

### 5.3 服务（`service.py`）

```python
class SubagentService:
    def register_provider(self, p: SubagentProvider) -> Callable[[], None]
    def get_provider(self, name: str) -> SubagentProvider | None

    async def start_activation(self, spec: SubagentActivationSpec) -> SubagentActivation
    async def send_message(self, sender: Agent, target_id: str, content: str) -> str   # 返回 messageId
    def interrupt(self, target_id: str, *, requester: Agent) -> None
    def list_children(self, parent_session_id: str) -> list[dict]        # 读 catalog 投影
    def list_descendants(self, parent_session_id: str) -> list[dict]
    async def wait_for_children(self, parent: Agent) -> bool             # 「父等子」的汇合点
    async def drain_descendants(self, parent: Agent) -> None             # 父 dispose 时子先释放
```

内部管理器（可放同一文件或 `manager.py`）：

| 组件 | 职责 |
|---|---|
| `Activation`（内部记录） | `child_id` / `parent` / `delivery` / `result_future` / `owned_children: set` / `release_slot` / `ended` 等 |
| `ActivationPool` | 每棵 activation 树的活跃子级名额（`max_active_subagents`，默认 8），**先占后释放，不排队** |
| `ChildLock` | 同一 `child_id` 上的投放/释放串行化（`asyncio.Lock` 或 Promise 链） |
| `settlement watcher` | 监听子会话的 `session/event`：`turn/end` + 子级 `owned_children` 清空 + inbox 为空 → 结算 |
| 生命周期事件 | `subagent/start`、`subagent/end`（用 `subagent_id` 配对），可与 `subagent/catalog` 合并发布 |

**结算判定**（从 dsh 移植，核心 5 条）：
1. 子级 `when_idle()` 且 **没有 owned children** 且 **inbox 为空**（next_step / next_turn 都空）；
2. 取本次 activation 期间追加的子日志（`output_start_seq` 之后）；
3. `output = final_assistant_output(events)`（规则见 §4.3）；`stop_reason = 最后一轮 turn/end 的 kind`（失败且没有后续成功 turn → `error`）；
4. 释放资源（子 agent 的 `AgentHandle.dispose()`）→ 收回名额；
5. 若 `delivery == 'parent'`：`parent.steer/inject(create_settlement_message(...))`；若 `caller`：只 resolve `result`。

### 5.4 血缘树（在 pyagent 里怎么落）

pyagent 的 session 日志是「只追加事件 + JSONL 持久化」，正好可以照搬 dsh 的两个持久点：

| dsh | pyagent 里的写法 |
|---|---|
| 子会话 header 的 `parentSession` / `origin` / `delegationDepth` | 子 `session` 上加 header 扩展字段，或子会话第一条事件 `subagent/descriptor`（推荐事件，不用改持久化格式） |
| 父级 `subagent/catalog` 事实 | 父 `session.append("subagent/catalog", SubagentCatalogData(child_id, label, mode, created_at))`，仅记日志、非 surface |
| `subagent/descriptor`（子级内） | 子 `session.append("subagent/descriptor", ...)`，记录 `provider / mode / label / agent_provider / agent_model / depth` |
| 目录投影 | 一个只做折叠的纯函数 `fold_catalog(events) -> list[entry]`，扫描父会话日志 |
| 发现 | `list_children(parent_id)` 只读父日志；`list_descendants` 递归读子日志的 catalog（按需懒加载 `SessionsService.get/open`） |

**深度**：`delegation_depth(agent) = max(header/descriptor 里的 depth, agent.options.subagent_depth or 0)`，
只增不减（跟 dsh 一致）；`resolve_child_depth(parent, max_depth)` 每次委派时重新算。

**parent_agent**：pyagent 的 `CreateAgentOptions.parent_agent` 已经存在（`agent/types.py:78`），
把它真正接上：`AgentRegistry.create` 记录 owner，`is_owned_by(id, owner)` 可查；
`AgentRegistry.create` 的 `dispose` 走「先子后父」（`drain_descendants`）。

### 5.5 委派工具（模型可见）

`subagent`（spawn，默认）：

```json
{
  "name": "subagent",
  "description": "Delegate a self-contained task to a subagent (a separate agent that works in its own context). It does not share this conversation's context, so include everything it needs. Returns a child id immediately; the result arrives later as a completion notice.",
  "parameters": {
    "type": "object",
    "properties": {
      "prompt": {"type": "string"},
      "label": {"type": "string"},
      "cwd": {"type": "string"},
      "max_depth": {"type": "integer", "minimum": 0}
    },
    "required": ["prompt"]
  }
}
```

- 工具**立即返回** `"started subagent <child_id>"`（值 `{kind:"activation", subagent_id}`），不阻塞父级；
- 成功后，结算通知以**用户消息**进入父级 inbox（`source = subagent-settled`）：
  ```
  Background subagent <id> finished and will do no further work unless you send it more.
  Its closing message:
  <output 文本块>
  ```
- 控制工具（二期或同期）：`send_message(agent_id, message)`、`interrupt_agent(agent_id)`、`list_agents()`。

### 5.6 并发（在 pyagent 里的对应物）

- **`max_active_subagents`**：每个「顶层父级」建一个 `ActivationPool`；子级创建前 `reserve()`，
  子级（含后代）全部结算后 `release()`；超限抛 `SubagentError("ACTIVATION_LIMIT_REACHED")`；
- **`max_depth`**：默认 1（0 禁止），工具参数可覆盖，`provider-managed` 留给外部 provider；
- **`ChildLock`**：`asyncio.Lock` 按 `child_id` 分桶，串行化 `send_message` / `dispose` / 结算；
- **并行发起**：父级模型在同一 assistant 消息里发多个 `subagent` 调用 → `tools` 流水线的 `run_calls`
  已支持 `maxParallelToolCalls` 并发调度（`base.yml` 里 `maxParallelToolCalls: 4`），
  每次 `start_activation` 很快返回 child_id，真正的工作在后台 `asyncio.Task` 里跑；
- **父级不要空等**：`wait_for_children(parent)` 供宿主的 idle 汇总用——只在“只剩等待结果”时调用；
  在 pyagent 里对应 `TurnLoop` 的 `turn/end` 之后检查「父级 idle 且有子级在跑」→ 不结束整个会话循环。

### 5.7 摘要回传（pyagent 里的对应物）

- 新增 `final_assistant_output(events)` 纯函数（与 dsh 同规则：最后一个非空 `assistant/message`，
  回退到累计文本流）；
- `create_settlement_message(child_id, result)` 构造 `UserMessage`（`source="subagent-settled"`），
  内容顺序与 dsh 对齐：状态行 → `Its closing message:` + output → （可选）`Structured result: JSON` → diagnostic；
- **只传摘要，不传子级 transcript**：父级上下文只多一条消息（KV Cache 前缀不变）；
- 子级想主动中途汇报 → 用 `send_message` 发一条带 `Agent <sender> sent a message:` 前缀的消息。

### 5.8 插件化（pyagent 里的对应物）

- `ctx.subagents` = 具名 `SubagentProvider` 注册表 + 管理器（`service.py`）；
- `SubagentProvider` 在 pyagent 里是 `Protocol` / 抽象基类：

```python
class SubagentProvider(Protocol):
    name: str
    capabilities: frozenset[str]        # {"agent_options", "agent_preset", "output_schema", "depth_limit"}
    inherits_parent_context: bool
    async def prepare_continuable(self, request: ContinuableCreateRequest) -> dict:
        """本地 provider：返回 {}（全新）或 {"seed": [...]}（fork 前缀）"""
    async def start(self, request: ResolvedSubagentStartRequest) -> SubagentRun: ...
```

- `SubagentPlugin.apply(ctx, config)`：
  - `ctx.provide("subagents", SubagentService(ctx, cfg))`；
  - 注册 `subagent` 工具（`ToolDefinition`，`execute` 调 `start_activation`）；
  - 注册系统提示 guidance section（`order = SECTION_ORDERS["TOOL_SUBAGENT"]`）：
    “一起启动相互独立的委派，并在它们运行时继续做有用的事”；
  - 监听 `tools/pre-execute`：`subagent` / `subagent_fork` 的 `max_depth` 校验；
  - **provider 生命周期**：`subagent/provider-added|removed` 事件 → 挂载/卸载对应的工具实例
    （pyagent 不重载插件，但可以监听 `ctx.on` 事件做同构效果）。
- 新 provider = 新增一个 `Plugin` 文件 + 在 `config/bundles/base.yml` 里加一行条目（`insert id: subagent`），
  **不改服务代码**。

### 5.9 与现有 `plan` / `agent_profiles` 的兼容

- **A/B 档案不变**：它们是顶层平级 agent；子 agent 是**运行时**创建的、按任务临时实例化，不写进 `PROFILES`。
- **子 agent 工具面**：默认继承父级可见工具集（`tools.visible(parent)`）**减去** `subagent` 自身
  （避免无限递归，或按 `max_depth` 控制）；可经 `agent_options` / `setup` 在子作用域 `restrict`。
- **子 agent 不能用 `approval` 提权**：与 dsh 一致，子级的审批策略钉为 `never`（fail-closed）。
- **`plan` 模式下**：委派工具应在 `readonly_tools` 白名单内（属只读探索）；除非 `plan` 的
  `enforce=ask` 策略另有配置。需要你在实施时确认这个取舍。
- **持久化**：`subagent/descriptor` 与 `subagent/catalog` 都是非 surface 事件，会走
  `session/persistence` 的 JSONL 落盘；`session/types.py` 注册事件名 + `event_registry.register(...)`。

### 5.10 测试与验收

新增 `tests/test_subagent.py`（参考 dsh 的 `subagent/tests/` 选取最关键的场景）：

1. `spawn`：`start_activation` 立即返回 child_id；后台任务跑完后父级收到一条 `source="subagent-settled"` 的用户消息，内容含子级最后一条**非空** assistant 文本，**不含**子级 transcript；
2. **摘要规则**：子级最后一条 assistant 消息为空（只有 usage）时回退到之前的非空消息或累计文本流；
3. **交付模式**：`delivery="caller"` 不发父级通知，`result` Future 解析为 `SubagentResult`；
4. **深度**：`max_depth=0` 禁止委派（工具调用返回出错结果）；`max_depth=1` 时子级再委派被拒，且子级深度 = 1 持久化；
5. **并发池**：`max_active_subagents=1` 时第二个 activation 以 `ACTIVATION_LIMIT_REACHED` 被拒（不排队）；
   一个结算后名额归还；
6. **血缘**：父会话日志有 `subagent/catalog`（child_id/label/mode），子会话日志有 `subagent/descriptor`；
   `list_children(parent)` 不打开子会话即可返回目录；
7. **控制**：`send_message` 只允许相邻（父→直接子、子→直接父）；`interrupt` 只允许后代；
   `list_agents` 按目录顺序返回 `running/inactive`；
8. **fork**：子级 seed = 父级最后一个 `turn/end` 之前的前缀；父级后续新事件不进入已创建子级；
9. **结算**：子级失败且无后续成功 `turn/end` → `stop_reason="error"`；清理失败不覆盖已捕获结果；
10. **插件化**：注册第二个 provider（如 `fork`，工具名 `subagent_fork`）后，模型可见两个工具；
    注销 provider → 工具释放。

### 5.11 实施里程碑（建议）

| 里程碑 | 内容 | 验收 |
|---|---|---|
| M1 契约 + 血缘 | `types.py`、`ctx.subagents` 服务骨架、provider 注册表、`subagent/descriptor` + `subagent/catalog` 事件与折叠 | `list_children` 能从父日志读出目录 |
| M2 进程内 spawn | `SpawnProvider` + 管理器（activation、结算监视、摘要回传） | `spawn` 场景 1~3、9 通过 |
| M3 工具层 | `subagent` 工具 + `guidance` section + 深度/池限制 | 场景 4~5、10 通过 |
| M4 控制面 | `send_message` / `interrupt_agent` / `list_agents` + 相邻权限 | 场景 7 通过 |
| M5 fork + 文档 | `ForkProvider`（可选）、`specs/13-subagent.md`、Web 面板展示子级（可选） | 场景 8 通过 |

---

## 6. 一句话对照表

| 关注点 | dsh 的做法（可抄） | pyagent 现状 |
|---|---|---|
| 委派入口 | `ctx.subagents.startActivation` + 模型工具 `subagent`（立即返回 child_id） | 无 |
| 子 agent 种类 | provider 插件（spawn / fork / acp / codex / claude-code / sdk） | 无 |
| 控制 | 相邻关系 + `send_message` / `interrupt_agent` / `list_agents` | 无 |
| 血缘树 | 运行期 owner + 持久 `subagent/catalog`（父）与 `subagent/descriptor`（子） | `parent_agent` 字段空置，无血缘字段 |
| 并发 | `maxDepth` + `maxActiveSubagents` 池（不排队）+ `ChildLock` + 并行发起、后台执行 | 无 |
| 摘要回传 | 终态一条 user 通知：status + 最后非空输出 + structured + diagnostic | 无 |
| 插件化 | 一个服务多 provider；`provider-added/removed` 驱动工具挂卸 | 无（A/B 是平级档案，不是子代理） |

> 结论：EasyAgent 需要**新增**而不只是**修改**——按 `pyagent/plan` 的包形态新增 `pyagent/subagent`，
> 并在 `agent/types.py`、`session/types.py`、`prompt/types.py` 做最小接入。
> 本文档即实施依据；如需我直接按第五节的蓝图落地 `M1~M3`，请回复确认范围。
