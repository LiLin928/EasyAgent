# pyagent 改造方案：Web 模式加载 sandbox/approval/fs + 方案 1（A 写文件 / B 写代码）

> 范围：只给方案，不改代码。所有结论基于当前源码核对。
> 目标：① `--web` 模式把 `sandbox + approval + fs` 完整加载并真正生效；② 启动两个有分工的智能体 A/B，Web 端可分别对话。

---

## 第一部分：现状盘点

### 1.1 `--web` 当前加载了哪些条目

`cli.py: cmd_run()` → `bundles = ("base", "web")`，只有这两份 YAML。`sandbox.yml` 里的三项**全部没加载**：

| 文件 | 条目 | 提供的服务 | `--web` 是否加载 |
|---|---|---|---|
| base.yml | kernel（示例） | `kernel_ready`（占位，无用） | ✅ |
| base.yml | session | `sessions`（root=None，**纯内存**） | ✅（但没开持久化） |
| base.yml | llm | `llm` + DeepSeek 适配器 | ✅ |
| base.yml | tools | `tools` + 5 个内置工具 | ✅ |
| base.yml | agent | `agents` | ✅ |
| base.yml | prompt | `system_prompt` | ✅（但作用域没接上） |
| base.yml | skill | `skills` + skill/create_skill 工具 + pre-step 注入 | ✅ |
| **sandbox.yml** | **sandbox** | `sandbox`、`sandbox_policy`（workspace-write） | ❌ |
| **sandbox.yml** | **approval** | `approval`（policy: ask） | ❌ |
| **sandbox.yml** | **fs** | `fs`（SandboxFsService，因为 config `sandbox: true`） | ❌ |
| web.yml | server | `web_server` | ✅ |
| web.yml | web（示例） | `web_ui`（占位，无用） | ✅ |

`--dump-config` 走的是 `base + sandbox + web`，所以打印出来的配置看着"全"，但真正 `--web` 启动没有那三项。

### 1.2 「加载了」不等于「生效」—— 必须一起修的 8 个断点

即使把 `bundles` 改成 `("base", "sandbox", "web")`，下面这些点不修也只会有服务没人用：

| # | 断点 | 现状（源码位置） | 不修的后果 |
|---|---|---|---|
| 1 | **审批没有任何触发方** | 全仓库没有任何 `ctx.on("tools/pre-execute", ...)` 监听者；`ApprovalPlugin` 只 `provide("approval")`，不会 Ask | 加载了 approval 服务，工具照样直接跑，永远不弹窗 |
| 2 | **bash 的 sandbox 的 cwd 来源错** | `tools/builtin.py:_bash_exec` 取 `session.cwd`（`Session` 没有 `cwd` 属性）→ 回退 `os.getcwd()`；且子进程没传 `cwd=` | 沙箱的 `writable_roots` 绑在进程启动目录，A/B 无法各自工作目录 |
| 3 | **fs 的沙箱检查空转** | `fs/plugin.py` 用 `SandboxFsService(ctx)` 构造，`_agent=None`；`_check_write()` 里 `sp.resolve(None)` → `writable_roots=()` → `workspace-write` 的越界判断被 `and policy.writable_roots` 跳过 | 只有改成 `read-only` 才拦得住；workspace-write 实际不限制路径 |
| 4 | **session 不落盘** | `session/plugin.py` 读 `config.root`，bundle 里 `{}` → `root=None` | 进程重启会话历史全丢 |
| 5 | **prompt 作用域没接上** | `agent/loop.py:_reconcile_system()` 调 `sp.reconcile_system(self._session)`，**没传 scope / prompt_ctx** | 即使给 agent 注册了 scoped 段落，也不会被渲染；A/B 只能共用一段话 |
| 6 | **配置项有几项根本没被插件读取** | `base.yml` 的 `agent.maxParallelToolCalls` / `maxTurns`、`tools.mode`、`llm.model` 在对应 plugin 里都没读；cli 硬编码 `max_parallel_tool_calls=4` | 改 YAML 不生效，只能改代码（本方案顺手统一） |
| 7 | **skill 目录取 cwd 也没走 agent** | `skill/plugin.py:on_pre_step` 取 `session.cwd` → 回退 `os.getcwd()` | A/B 各自的 `.dsh/skills` 不会按工作目录区分 |
| 8 | **审批审计不进会话 & 不区分 agent** | `ApprovalService._audit` 只在 `bind_session` 后写会话；`_ask_approval` 调 `approval.request(req)` 不带 `session_id`；`ApprovalRequest` 没有 agent 字段 | 审计事件丢失；多 agent 时弹窗分不清是谁的 |

其他已发现的小点（非必须，但改造时建议顺手处理）：

- `WebRuntime._listen()` 里 `on_session_event` 发出去的 `event_to_dict(event)` **不带 session_id**（多 agent 时前端分不清事件属于谁）；
- `on_assistant_stream` 的 payload `{type, text}` 也**不带 agent id**；
- `cli.py` 覆盖 `ws.config` 之后没有重新做回环校验；
- `restrict` 的 disposer 挂在 tools 插件 fiber（`ToolsService.restrict → registry.restrict → self._ctx.effect`），不是挂在 agent 自己的 scope fiber，agent dispose 后 restriction 对象还留在 `ToolRegistry._scoped[agent]` 里（对象被 agent 引用着，算小泄漏，不影响功能）。

---

## 第二部分：改造后的目标态

### 2.1 加载后的服务全景

```
kernel_plugin → kernel_ready（占位，保留不动）
session       → sessions（开启 root 持久化）
llm           → llm（DeepSeekAdapter）
tools         → tools（5 内置 + skill + create_skill）
agent         → agents
prompt        → system_prompt
skill         → skills
sandbox       → sandbox + sandbox_policy（workspace-write）
approval      → approval（policy ask + ask_tools 白名单）
fs            → fs（SandboxFsService，按 agent 策略校验）
server        → web_server
web           → web_ui（占位）
```

### 2.2 A / B 两个智能体的分工设计

| 项 | A（文档/文件智能体） | B（编码智能体） |
|---|---|---|
| session_id | `A` | `B` |
| 模型 | `deepseek-chat` | `deepseek-reasoner` |
| 工作目录 `meta.cwd` | `<workspace>/A` | `<workspace>/B` |
| 可见工具（allow） | `read_file`、`write_file`、`glob`、`grep`、`skill`、`create_skill` | `read_file`、`write_file`、`bash`、`glob`、`grep`、`skill`、`create_skill` |
| 系统提示（scoped 段落） | 「你负责把内容整理成文档文件，不要写代码、不要执行命令」 | 「你负责编写/修改/调试代码，可用 bash 执行命令」 |
| 沙箱 | `workspace-write`，写根 = `<workspace>/A` | `workspace-write`，写根 = `<workspace>/B` |
| 需审批工具（`ask_tools`） | `write_file` | `bash`、`write_file` |

默认 Web 会话设为 `A`；前端提供下拉在 A/B 间切换。

---

## 第三部分：改动清单（按文件）

### 3.1 `src/pyagent/cli.py` —— 加载三个 bundle + 按 profile 建多个 agent

1. `cmd_run()` 里：
   ```python
   bundles = ("base", "sandbox", "web") if args.web else ("base", "sandbox")
   ```
   （headless `--task` 也建议带上 sandbox，保持行为一致；不想带就保留 `("base",)`。）
2. 新增 `--workspace` 参数（默认 `./workspace`），启动时确保 `<workspace>/A`、`<workspace>/B` 存在（`mkdir(parents=True, exist_ok=True)`）。
3. 把"只建 main"换成遍历 profile 列表（见 3.2）：
   ```python
   from pyagent.agent_profiles import build_agents
   handles = build_agents(ctx, workspace=Path(args.workspace))
   ctx.web_server.runtime.set_session_id("A")      # 默认会话
   ```
4. 不再硬编码 `max_parallel_tool_calls=4` 的话，可保留（与 base.yml 默认一致）。
5. 顺手修回环：覆盖 `ws.config` 后若 `host not in ("127.0.0.1","localhost")` 直接 `ValueError`。

### 3.2 新增 `src/pyagent/agent_profiles.py` —— 智能体档案（方案 1 核心）

一个数据类 + 一个创建函数，把「创建 agent 时要做但当前没人做」的三件事封装起来：

```python
@dataclass(frozen=True)
class AgentProfile:
    id: str
    model: str
    cwd: str                    # 相对 workspace 的子目录名，如 "A"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    role_prompt: str = ""       # 系统提示里的角色段
    max_parallel_tool_calls: int = 4

PROFILES = (
    AgentProfile(id="A", model="deepseek-chat", cwd="A",
                 allow=("read_file","write_file","glob","grep","skill","create_skill"),
                 role_prompt="你负责把内容整理成文档文件……"),
    AgentProfile(id="B", model="deepseek-reasoner", cwd="B",
                 allow=("read_file","write_file","bash","glob","grep","skill","create_skill"),
                 role_prompt="你负责编写/调试代码……"),
)

def build_agents(ctx, workspace: Path) -> dict[str, AgentHandle]:
    handles = {}
    for p in PROFILES:
        cwd = workspace / p.cwd
        cwd.mkdir(parents=True, exist_ok=True)
        h = ctx.agents.create(CreateAgentOptions(
            session_id=p.id,
            meta={"cwd": str(cwd), "role": p.id},
            options=AgentOptions(provider="deepseek", model=p.model,
                                 max_parallel_tool_calls=p.max_parallel_tool_calls),
        ))
        # ① 工具权限：只在这个 agent 的 scope 上过滤继承面
        #    agent.ctx 是 TurnLoop.__init__ 里 ctx.scoped(self) 得到的 scoped ctx，
        #    scope key 就是 agent 本身；schemas()/execute() 都按 scope 走 visible(scope)
        h.agent.ctx.tools.restrict(allow=list(p.allow), deny=list(p.deny) or None)
        # ② 系统提示：scoped 段落（同名遮蔽 global）
        ctx.resolve("system_prompt").section(
            PromptSection(name=f"role_{p.id}", order=0, text=p.role_prompt),
            scope=h.agent,
        )
        handles[p.id] = h
    return handles
```

> 注意：`restrict(allow=[])` 视为空 filter 会抛错（`registry.restrict` 检查 `if not allow and not deny`），所以 `deny` 为空时要么传 `None`，要么保证 `allow` 非空——上面两种都满足。

### 3.3 `src/pyagent/agent/loop.py` —— 让系统提示按 agent 作用域渲染

`_reconcile_system()` 一行改动：

```python
async def _reconcile_system(self) -> None:
    sp = self._loop_ctx.try_resolve("system_prompt")
    if sp is None:
        return
    from pyagent.prompt.types import PromptContext
    pctx = PromptContext(agent=self, session=self._session,
                         cwd=self.meta.get("cwd"))
    await sp.reconcile_system(self._session, scope=self, prompt_ctx=pctx)
```

效果：A 的系统提示 = `harness_identity` + `role_A`；B 的系统提示 = `harness_identity` + `role_B`；各自作为自己会话的节点 0，文本不变时不重复写事件。

（可选顺手：`turn()` 里用上 `self.options.max_turns` 做上限保护，防模型无限调工具。）

### 3.4 `src/pyagent/tools/builtin.py` —— 工作目录按 agent 解析

新增一个小工具函数，然后 read_file / write_file / glob / grep 都用它解析相对路径：

```python
def _agent_cwd(run_ctx) -> Path:
    agent = getattr(run_ctx, "agent", None)
    cwd = getattr(agent, "meta", {}).get("cwd") if agent is not None else None
    return Path(cwd) if cwd else Path.cwd()

def _resolve_path(run_ctx, raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else _agent_cwd(run_ctx) / p
```

- `read_file` / `write_file` / `glob` / `grep`：把 `Path(args["path"])` 改成 `_resolve_path(run_ctx, args.get("path", "."))`；
- `_bash_exec`：
  - `cwd` 改为 `agent.meta.get("cwd") or session.cwd or os.getcwd()`；
  - `policy = policy_svc.resolve(run_ctx.agent, cwd=cwd)` 不变；
  - `create_subprocess_exec(..., cwd=cwd)` 和 `create_subprocess_shell(..., cwd=cwd)` 都补上 `cwd=`，让"沙箱写根"和"命令实际工作目录"一致；
- `write_file` 调 `fs.write/edit` 时把 `agent=run_ctx.agent` 传进去（配合 3.5）。

### 3.5 `src/pyagent/fs/service.py` —— 让 fs 沙箱真正按 agent 检查

1. `FsService.write / edit`（以及 `LocalFsService`、`SandboxFsService` 的实现）增加可选关键字参数 `agent: Any = None`，默认 `None` 保持旧调用兼容（测试里的直接调用不受影响）。
2. `SandboxFsService._check_write(self, target, agent=None)`：
   ```python
   def _policy(self, agent=None):
       sp = self.ctx.try_resolve("sandbox_policy")
       if sp is None:
           return None
       cwd = getattr(getattr(agent, "meta", None), "get", lambda *_: None)("cwd")
       return sp.resolve(agent, cwd=cwd)
   ```
   - `policy is None` 或 `mode == "danger-full-access"` → 放行；
   - `mode == "read-only"` → 拒绝（现有逻辑）；
   - `mode == "workspace-write"`：**当 `writable_roots` 为空时用进程 cwd 兜底**（`writable_roots([os.getcwd()])`），不要再跳过检查；然后 `is_within_roots(...)` 不通过 → `FsError(..., "FS_SANDBOX_DENIED")`。
3. `write()` / `edit()` 把 `agent` 透传给 `_check_write`。

### 3.6 审批真正接上：`approval/plugin.py` + `approval/types.py` + `tools/pipeline.py`

**（a）`approval/plugin.py`：配置 + 注册 `tools/pre-execute` 监听者**

`sandbox.yml` 的 approval 配置改成：

```yaml
- id: approval
  name: pyagent.approval.plugin
  config:
    policy: ask
    ask_tools: [bash, write_file]
```

插件 apply 里：

```python
cfg = config or {}
svc = ApprovalService(ctx)
ctx.provide("approval", svc)
policy = cfg.get("policy", "ask")
if policy in ("ask", "never"):
    svc.set_policy(None, policy)
ask_tools = set(cfg.get("ask_tools") or [])

async def gate(exec_, nxt):
    # 只决定"是否需要问人"；是否放行由 ApprovalService + 浏览器回答决定
    if svc.get_policy(getattr(exec_.run_ctx.session, "id", None)) == "never":
        return await nxt()
    if exec_.tool_name in ask_tools:
        return Ask(subject=exec_.tool_name,
                   reason=f"允许执行 {exec_.tool_name} 吗？")
    return await nxt()           # 不在名单 → 交回默认 Allow

ctx.on("tools/pre-execute", gate)
```

> 注意 waterfall 的顺序语义：`gate` 调 `await nxt()` 得到下游/默认的 Allow 再原样返回；要拦就返回 `Ask`，不要调 next。`Ask` 在 `Pipeline._ask_approval` 里走 `approval.request(...)` → `approval/request` waterfall → `WebRuntime.ask_browser` → SSE `approval` → 浏览器弹窗 → `POST /api/approval/{id}`。超时 5 分钟 → `unavailable` → deny；只有 `allowed-once` 放行。

**（b）`tools/pipeline.py: _ask_approval`**

- `approval.request(req, session_id=getattr(exec_.run_ctx.session, "id", None))` —— 让 `ApprovalService._audit` 能把 `approval/asked` / `approval/decided` 写进对应会话日志；
- `_make_approval_request(...)` 构造 `ApprovalRequest` 时带上 `agent_id = getattr(exec_.run_ctx.agent, "id", None)`。

**（c）`approval/types.py`**

`ApprovalRequest` 增加 `agent_id: str | None = None` 字段（默认值，向后兼容测试）。

**（d）`server/runtime.py: ask_browser`**

SSE `approval` 载荷里加入 `"agent_id": getattr(req, "agent_id", None)`，前端弹窗就能标注「来自 A / B」。

**（e）`sandbox.yml` 同时确认 sandbox 配置**

保持 `sandbox: { mode: workspace-write }`。但要在启动日志里做一次探测/提示：如果 Windows ACL 探针失败，bash 会 `SandboxUnavailableError`（fail-closed）。提供两种明确选择，不许静默降级：
- 想保留沙箱 → 修环境（杀软拦截 `CreateRestrictedToken` / `SetNamedSecurityInfoW`）；
- 先只想用审批 → 把 `sandbox.yml` 的 mode 显式改成 `danger-full-access`（`SandboxService.confine` 对该模式直接返回原 argv，bash 也跳过 confine），审批仍照常弹。

### 3.7 `src/pyagent/skill/plugin.py: on_pre_step`

cwd 优先级改为 `agent.meta.get("cwd")` → `session.cwd` → `os.getcwd()`，这样 A/B 可以各自有 `.dsh/skills`。

### 3.8 `src/pyagent/server/runtime.py` —— 多 agent 运行时

当前 `WebRuntime` 只有一个 `_session_id`。最小改法（保持旧方法签名兼容测试）：

```python
def resolve_id(self, agent_id: str | None = None) -> str | None:
    if agent_id:
        return agent_id
    return self._session_id or self.agent_id

def agent(self, agent_id: str | None = None) -> Any:
    agents = self.ctx.try_resolve("agents")
    sid = self.resolve_id(agent_id)
    return agents.get(sid) if (agents and sid) else None

def session(self, agent_id: str | None = None) -> Any:
    sessions = self.ctx.try_resolve("sessions")
    sid = self.resolve_id(agent_id)
    return sessions.get(sid) if (sessions and sid) else None

def agent_ids(self) -> list[str]:
    agents = self.ctx.try_resolve("agents")
    return [a.id for a in agents.all()] if agents else []
```

事件载荷加来源标识：

```python
def on_session_event(session, event):
    payload = {"session_id": session.id, **event_to_dict(event)}
    self.bus.publish("session", payload)

def on_assistant_stream(agent, chunk):
    aid = getattr(agent, "id", None)
    ... publish("assistant-chunk", {"agent_id": aid, "type": ..., "text": ...})
```

> `event_to_dict` 返回值如果本身带 `session_id` 会覆盖——先确认没有，没有就按上面写。

### 3.9 `src/pyagent/server/app.py` —— 接口加 agent 维度

| 接口 | 改动 |
|---|---|
| 新增 `GET /api/agents` | 返回 `{"agents": [{"id": "A"}, {"id": "B"}]}`（前端下拉用） |
| `POST /api/prompt` | body 支持 `{"text": "...", "agent": "B"}`；`rt.agent(body.get("agent"))`；仍返回 202 |
| `GET /api/session` | query `agent`（可选）→ `rt.session(agent)`，事件每项已是 dict，建议同样带上 `session_id`（或前端按请求的 agent 归属） |
| `GET /api/trace` | query `agent` |
| `POST /api/cancel` | body `{"agent": "B"}`（不传 = 当前会话） |
| `POST /api/approval/{id}` | 不变（id 全局唯一） |
| SSE `/api/events` | 不变；靠 payload 里的 `session_id` / `agent_id` 过滤 |

> 注意：SSE 是全局总线，A、B 的事件都会推到同一个连接；前端只吃当前选中 agent 的。两个 agent 同时运行时 `assistant-chunk` 也必须按 `agent_id` 过滤，否则流式文字会串台。

### 3.10 前端 `web/src/api.ts` + `web/src/App.vue`

- `api.ts`：
  - `postPrompt(text, agent)`、`fetchSession(agent)`、`fetchTrace(agent)`、`postCancel(agent)`、`fetchAgents()`；
  - `EventStream` 回调原样把整个 payload 交给页面（不用改结构）。
- `App.vue`：
  - 新增 `activeAgent = ref('A')` 和 `agents = ref<string[]>([])`，header 加一个 `<select>`；
  - 切换 agent：`stream.close()` → 清空 `nodes/events/streamingText` → `fetchSession(activeAgent)` 折叠 → `stream.connect(lastSeq)`；
  - `handlers.onSession(ev)`：`if (ev.session_id !== activeAgent.value) return`（轨迹面板也只显示当前 agent 的，或加一列 agent）；
  - `handlers.onChunk(ch)`：`if (ch.agent_id !== activeAgent.value) return`；
  - `handlers.onApproval(a)`：弹窗里显示 `来自 {{ a.agent_id }}：{{ a.subject }} — {{ a.reason }}`；
  - `send()` 传 `activeAgent`；`cancel()` 传 `activeAgent`。
- 改完 `cd web && npm run build` 重新生成 `web/dist`。

### 3.11 配置与文档

- `sandbox.yml`：approval 增加 `ask_tools: [bash, write_file]`；其他不变。
- `session` 想落盘：在 `base.yml` 的 session 条目加 `root: ./sessions`（或新加一个 profile patch，更推荐，不改内置 bundle）。
- 更新 README「Web 模式加载的 bundle」「API 端点表」「多智能体」章节；本文档 §1.2 的断点修复后把对应「注意」删掉。

---

## 第四部分：测试与验收

### 4.1 新增/修改的 pytest

| 测试 | 验证点 |
|---|---|
| `tests/test_config.py` 或新 `test_boot_web.py` | `--web` 的 bundles 确实提供 `sandbox`、`sandbox_policy`、`approval`、`fs` 四个服务；boot 后无 failed fiber |
| `tests/test_approval.py` | 注册新 gate 后：policy=ask + `ask_tools=["bash"]` → bash 进 `Ask` → 应答 `allowed-once` 放行 / `rejected` 拒绝 / 超时 unavailable 拒绝；非名单工具不问；policy=never 直接放行不弹窗；`approval/asked`+`decided` 写进对应 session 日志 |
| `tests/test_fs.py` | `SandboxFsService` 收到 `agent` 时：workspace-write 下 agent A 的 cwd 内可写、写到 B 的目录被 `FS_SANDBOX_DENIED`；`writable_roots` 为空时用进程 cwd 兜底 |
| `tests/test_tools.py` 或新 `test_builtin_cwd.py` | 两个 agent 不同 `meta.cwd`：`read_file`/`write_file`/`glob`/`grep` 的相对路径各自落在自己目录；bash 的 `cwd=` 生效 |
| 新 `tests/test_multi_agent.py`（方案 1 核心） | 建 A/B 后：`ctx.tools.schemas(A)` 不含 `bash`、`schemas(B)` 含；A 直接调 `tools.execute("bash", ..., scope=A)` 返回 `not available`；A/B 的 `reconcile_system` 产出不同 system 文本且分别作为各自节点 0；`handle.dispose()` 后 B 不可再取 |
| `tests/test_server.py` | `GET /api/agents`；`POST /api/prompt {agent:"B"}` 只推进 B 的 inbox；`/api/session?agent=B` 返回 B 的事件；SSE `session` 载荷含 `session_id`、`assistant-chunk` 含 `agent_id`、`approval` 含 `agent_id` |
| 前端 `web/src/reducer.test.ts` 不变 | reducer 仍是纯函数；agent 过滤是页面层逻辑 |

### 4.2 手工验收步骤

```bash
cd pyagent
uv run pytest -q
uv run python -m pyagent.cli --web --port 8000
```

1. 浏览器打开 `http://127.0.0.1:8000`，下拉里能看到 A/B；
2. 对 A 说「在 notes.md 写一段介绍」→ 弹审批（write_file）→ 允许一次 → `workspace/A/notes.md` 生成；A 的工具列表里没有 bash；
3. 切到 B，说「新建 hello.py 并运行」→ write_file/batch 各弹一次审批 → `workspace/B/hello.py` 生成并被 bash 执行；命令无法写 `workspace/A` 或工作区外（沙箱生效）；
4. 两个浏览器标签分别选 A/B 同时发消息：流式文字不串台，轨迹面板按 agent 分开；
5. 刷新页面仍能恢复各自的对话（内存内即可；若开了 session root 则重启也能恢复）；
6. 拒绝审批时，工具返回被拒结果，模型能继续回答；5 分钟不答按拒绝处理。

---

## 第五部分：实施顺序（建议分 4 个提交）

1. **提交 1「加载」**：`cli.py` bundles 改三件套 + 回环校验；`sandbox.yml` 加 `ask_tools`；`approval/plugin.py` 加 pre-execute gate；`pipeline.py` 传 session_id / agent_id；`runtime.py` approval 载荷加 agent_id。→ 验收：Web 模式能弹审批、bash 有沙箱（或明确 danger-full-access）。
2. **提交 2「fs / cwd 生效」**：`fs/service.py` 的 agent 参数与 workspace 检查兜底；`builtin.py` 路径与 bash cwd；`skill/plugin.py` cwd 优先级。→ 验收：per-agent 工作目录与 fs 沙箱用例通过。
3. **提交 3「方案 1」**：新增 `agent_profiles.py`；`cli.py` 用 profile 建 A/B；`loop.py` 的 `_reconcile_system` 传 scope/prompt_ctx；`server/runtime.py` 多 agent 化；`server/app.py` 新接口。→ 验收：`test_multi_agent.py` + `test_server.py` 新增用例通过。
4. **提交 4「前端」**：`api.ts` / `App.vue` 加 agent 选择与事件过滤；`npm run build`；更新 README 与注意点。

每步都能单独跑 `uv run pytest -q`，前三步不碰前端也不影响现有 258 条测试（接口的 agent 参数都是可选的，默认行为不变）。
