# pyagent：Python 智能体内核设计总纲

- 日期：2026-12-24
- 状态：设计定稿，待评审
- 目标：用 **Python** 从零实现一个 AI 智能体（agent harness），**内核自写**，结构严格对照 [DeepSeek Harness](D:\4-MyProject\dsh) 设计
- 目的：**学习与研究** —— 通过亲手用 Python 实现一遍，理解 dsh 的核心机制；同时理解「同一套设计在另一种语言中如何落地」

> 与 TypeScript 版（`docs/superpowers/specs/`）的定位相同：技术栈换为 Python，其余决策不变。
> 本文与 `00`~`11` 共 12 份文档，存放于 `pyagent/specs/`。

---

## 一、已确认的决策

| 决策点 | 结论 | 理由 |
|---|---|---|
| 与 dsh 的关系 | **纯自研内核**，不依赖 dsh 运行时 | 自己写才能看清每一步 |
| 用途 | **学习/研究原型** | 完整实现机制，不砍功能 |
| 架构路线 | **方案 A：事件溯源为主轴** | 会话日志是唯一真源，最能体现 dsh 核心设计 |
| 插件机制 | **完整复现 Cordis 语义** | Context/Service/Fiber/effect/五种事件全部自写 |
| 内核实现 | **壳子自写，严格对照 dsh 结构** | 目录、分层、命名对齐 dsh，便于边写边读源码 |
| 语言 | **Python 3.11+**（由 uv 管理） | 3.11 起 `ExceptionGroup`/`TaskGroup` 可用；环境已就绪；`async/await` 足以承载异步循环 |
| 依赖 | **pydantic + httpx + fastapi/uvicorn + rich + typer** | 适度依赖，不引入 Web 框架全家桶以外的重物 |
| 环境管理 | **uv**（`uv venv --python 3.11`、`uv run ...`、`uv.lock`） | 自动下载/复用 Python 3.11；锁文件钉死依赖；无需手建 virtualenv |

### 环境现状（已核实）

- Python：**3.11.15**（uv 管理的 CPython，`uv venv --python 3.11` 自动选中）
- 依赖（`uv run` 内实测）：`pydantic 2.14.4`、`httpx 0.29.0`、`fastapi 0.168.4`、`uvicorn 0.51.0`、`rich 15.0.0`、`typer 0.25.1`、`pytest 9.2.0`、`pytest-asyncio 1.5.0`
- 工具：`uv 0.11.4`；项目根 `pyagent/pyproject.toml`，锁文件 `pyagent/uv.lock`，虚拟环境 `pyagent/.venv`
- 工作目录：`D:\4-MyProject\deepseek-harness\newagent\pyagent`

### uv 开发约定（开发时统一遵循）

```bash
# 在 pyagent/ 目录下
uv venv --python 3.11          # 首次：创建 3.11 虚拟环境（已建好）
uv sync                        # 同步依赖到 .venv（pyproject.toml ↔ uv.lock）
uv run pytest                  # 跑测试
uv run python -m pyagent.cli   # 跑 CLI
uv add <pkg>                   # 加依赖（写 pyproject 并更新锁文件）
```

**规则：不直接调用系统 `python`/`pip`** —— 系统 Python 是 3.10.11，与项目的 3.11 不一致。所有命令都经 `uv run` 执行，保证版本与依赖一致。

**Python 3.11 带来的能力**（相对 3.10）：
- `ExceptionGroup` / `except*`：并发工具批次的多错误聚合可直接用
- `asyncio.TaskGroup`：比手动 `gather` 更容易保证取消语义
- `typing.Self`：`Agent` 协议、`Fiber` 等返回自身的方法更易标注

### 为什么是 Python

| 好处 | 说明 |
|---|---|
| `asyncio` 原生 | dsh 的流式、并发工具、waterfall 都能直接对应 `async` 语义 |
| `match` / `case` | 判别联合的写法与 TypeScript 接近，对照阅读成本低 |
| 类型标注 + `Protocol` | 可表达「契约与实现分离」，`Protocol` 即 TS 的 `interface` |
| `pydantic` | 承担 schema 校验（替代 dsh 的 schemastery/standard-schema） |
| 学习门槛低 | 语法噪音少，能更专注在机制本身 |

---

## 二、可学习性设计原则

四条贯穿全部模块，与 TS 版一致。

1. **注释标注 dsh 对应源码位置** —— 每个关键实现旁写 `# 对应 dsh: <path>:<line>`。
2. **每个机制配一张时序图** —— Mermaid 写在模块设计文档中。
3. **每个模块都有「刻意简化声明」** —— 明确列出没实现的部分。
4. **用运行日志印证理解** —— 用一次真实运行的事件日志逐条对照。

额外加一条 **Python 特有的对照提示**：凡 dsh 中依赖 TypeScript 类型系统的技巧（声明合并、判别联合、`branded` 类型），文档会说明「在 Python 里用什么替代，以及代价」。

---

## 三、Python 与 TypeScript 的关键差异及处理

这是 Python 版设计里最值得单独学习的一节：**同一套设计换一种语言，哪些地方会变**。

| dsh（TypeScript） | Python 里的处理 | 代价 / 注意 |
|---|---|---|
| `declare module` 声明合并扩展 `EventMap` / `SessionEventMap` | **注册表式**：模块在 import 时调用 `registry.register_event(...)`；`EventMap` 用 `dict[str, type[Event]]` 的**运行期注册表** | 失去编译期穷尽检查，靠测试覆盖 |
| 判别联合 `{type:'a', ...} \| {type:'b', ...}` | **`dataclass` + `Literal` 字段**，用 `match event.type` 分支 | Python 3.10 的 `match` 支持字面量模式，较接近 |
| `branded` 类型（`Branded<'ToolCallId'>`） | **`NewType`** 或带 `__brand__` 标注的 `str` 子类 | `NewType` 在运行期即 `str`，仅类型检查器区分 |
| `readonly` + `Object.freeze` | `@dataclass(frozen=True)` / `tuple` / `MappingProxyType` | 运行期可绕过但默认难以修改 |
| `Promise` / `resolver` 一次性 | `asyncio.Future` 一次性 resolve | 需显式 `set_result`，重复会抛 `InvalidStateError` |
| `AbortController` | **`asyncio.Task` 取消** + 自定义 `CancelToken`（或 `anyio.CancelScope`） | 协作式，需要 `await` 点才能感知 |
| `Proxy` 拦截 `ctx.tools` | `__getattr__` + `__getitem__` 双通道 + `.pyi` 存根 | 显式解析优先，见下 |
| `ctx.effect()` 返回 `Disposable` 函数 | `Disposable` 是 `Callable[[], Awaitable[None] \| None]`，或 `contextlib` 风格的 `__enter__/__exit__` | 建议统一返回可 `await` 的闭包 |
| `WeakMap<object, T>` 按对象身份 | **`WeakKeyDictionary`**（需要可弱引用，dataclass 默认可以） | 与 TS 一致，用于观测状态、scope |
| `async function*` 流式 | `async def` + `yield` → `AsyncIterator[StreamChunk]` | 语义一致 |

### 一个必须做的取舍：`ctx.<service>` 的访问方式

经过讨论确定：

- **双通道**：`ctx.tools`（`__getattr__`）与 `ctx["tools"]`（`__getitem__`）都可用；
- **另加 `.pyi` 存根** 让类型检查器（mypy/pyright）有补全。

```python
# 运行时：显式解析，不用 Proxy 魔法
class Context:
    def __getitem__(self, name: str) -> Any:
        return self._resolve(name)

    def __getattr__(self, name: str) -> Any:
        # 仅对非 dunder 属性走服务解析
        if name.startswith("__"):
            raise AttributeError(name)
        return self._resolve(name)
```

**为什么不复刻 Proxy 的"读即解析"全部语义**：显式 `ctx["tools"]` 在调试器里能 settrace、在堆栈里能看见；并且 Python 的 `__getattr__` 对 `copy`/`pickle` 等会带来干扰。这是「学机制，不学框架魔法」的取舍。

---

## 四、模块清单

共 **12 个模块** + 2 个薄服务。每个模块有独立设计文档。

| # | 模块 | 目录 | 服务 | 文档 |
|---|---|---|---|---|
| 1 | 内核 | `pyagent/kernel/` | 无（基础设施） | [01-kernel.md](./01-kernel.md) |
| 2 | 配置装配 | `pyagent/config/` | `ctx.boot` | [02-config.md](./02-config.md) |
| 3 | 会话日志 | `pyagent/session/` | `ctx.sessions` | [03-session.md](./03-session.md) |
| 4 | LLM 适配 | `pyagent/llm/` | `ctx.llm` | [04-llm.md](./04-llm.md) |
| 5 | 提示词 | `pyagent/prompt/` | `ctx.system_prompt` | [05-prompt.md](./05-prompt.md) |
| 6 | 工具 | `pyagent/tools/` | `ctx.tools` | [06-tools.md](./06-tools.md) |
| 7 | 智能体 | `pyagent/agent/` | `ctx.agents` | [07-agent.md](./07-agent.md) |
| 8 | 沙箱 | `pyagent/sandbox/` | `ctx.sandbox` | [08-sandbox.md](./08-sandbox.md) |
| 9 | 审批 | `pyagent/approval/` | `ctx.approval` | [09-approval.md](./09-approval.md) |
| 10 | 文件系统 | `pyagent/fs/` | `ctx.fs` | [10-fs.md](./10-fs.md) |
| 11 | Web 与 UI | `pyagent/server/` + `pyagent/web/` | `ctx.web_server` | [11-web.md](./11-web.md) |
| 12 | 技能 | `pyagent/skill/` | `ctx.skills` | [12-skill.md](./12-skill.md) |

### 两个薄服务

| 服务 | 目录 | 职责 | 为何不单独出详设 |
|---|---|---|---|
| `ctx.subprocess` | `pyagent/subprocess/` | 唯一进程入口：`asyncio.create_subprocess_exec` 封装、超时、输出收集 | 只是 `asyncio.subprocess` 的受控封装 |
| `ctx.shell` | `pyagent/shell/` | 命令语义：`resolve(request) -> Spec`，再交给 subprocess 或 sandbox | 关键设计（沙箱交接）在模块 08 说明 |

**必须守住的约束**：所有执行都必须经过 `ctx.subprocess`。插件绕过它直接 `asyncio.create_subprocess_exec`，沙箱就形同虚设。

`ctx.shell.resolve(request): Spec` 是两段式：**默认值必须在 `resolve()` 里显式解析，不能藏在 `run()` 里**。

---

## 五、依赖方向

**依赖只能向下。**

```
┌──────────────────────────────────────────────┐
│ pyagent/web/   （单页 HTML + 原生 JS，无框架） │
├──────────────────────────────────────────────┤
│ pyagent/server/  FastAPI + SSE                │
├──────────────────────────────────────────────┤
│ pyagent/agent/  tools/  session/              │
│ pyagent/llm/    sandbox/  approval/           │
│ pyagent/fs/     prompt/   config/             │
│ pyagent/subprocess/  shell/   （薄封装）       │
├──────────────────────────────────────────────┤
│ pyagent/kernel/  Context·Service·Fiber·Event   │
└──────────────────────────────────────────────┘
```

- `kernel` **不能 import 任何业务模块**。它只认 `str` 服务名与 `Protocol`。
- 业务模块之间**不能直接 import**，只能通过 `ctx.<service>` 取用。
- `web/` 只能通过 HTTP/SSE 访问后端。

这条约束让「agent 循环可替换」成为事实而非口号。

---

## 六、总体数据流

```
用户输入
   │
   ▼ POST /api/prompt
server  ──► ctx.agents.get(id).followup(text)
                  │
                  ▼
             TurnLoop.turn()
                  │
      ┌───────────┴────────────┐
      │ 1. append('turn/start')│  ← 会话日志：第一步就落盘
      │ 2. pre_step()          │  ← agent/pre-step waterfall（可 reject/enter）
      │ 3. append('step/start')│
      │ 4. request()           │  ← ctx.llm.prepare_call() + 流式
      │ 5. append('assistant/message')
      │ 6. run_calls()         │  ← ctx.tools 流水线
      │ 7. append('tool/result')
      │ 8. append('step/end')  │
      └───────────┬────────────┘
                  ▼
      SSE 推到浏览器 ← 全部来自 session/event
                  ▼
            浏览器 JS 渲染
```

**关键：浏览器收到的不是后端算好的 UI 状态，而是原始事件流。** 前端自己折叠成对话视图，保证「模型看到什么」与「用户看到什么」同源。

---

## 七、里程碑

| 里程碑 | 内容 | 可验证的标准 |
|---|---|---|
| M1 | kernel（Context/Service/Fiber/effect/事件） | 插件能挂载、卸载，注册逆序回滚 |
| M2 | config（cordis.yaml + patch 层叠） | `--dump-config` 输出与启动一致 |
| M3 | session（日志 + `derive_messages`） | 手工写事件，能推导出正确历史 |
| M4 | llm（适配器 + 流式 chunk） | 对着 DeepSeek API 跑通一次完整请求 |
| M5 | tools（注册表 + 流水线） | 工具能被调用，流水线顺序正确 |
| M6 | agent（TurnLoop） | 一次 turn 完整跑通 |
| M7 | sandbox + approval + fs | 危险命令被拒、审批通过后执行 |
| M8 | prompt（系统提示组装） | system 提示作为节点 0 出现 |
| M9 | server + web | 浏览器能对话、看到工具卡片 |
| M10 | skill（发现 / 目录注入 / `skill` / `create_skill`） | 项目里的 `SKILL.md` 出现在目录、能加载、能自动创建 |

---

## 八、术语对照

| 中文 | 代码 | dsh 对应 |
|---|---|---|
| 上下文 | `Context` | `Context` |
| 服务 | `Service` | `Service` |
| 纤维 / 插件实例 | `Fiber` | `Fiber` |
| 副作用 | `Effect` / `Disposable` | `Effect` |
| 轮次 | `turn` | `turn` |
| 步骤 | `step` | `step` |
| 表面 | `Surface` | `Surface` |
| 能力缝 | `seam` | `capability seam` |

---

## 九、下一步

各模块详细设计见同目录 `01-kernel.md` 至 `11-web.md`。

实现计划（任务拆分与顺序）在规格评审通过后由 `writing-plans` 技能生成。
