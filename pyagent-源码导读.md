# pyagent 源码导读：从启动到一次对话的完整后台流程

> 对象：`D:\4-MyProject\deepseek-harness\newagent\pyagent`
> 入口命令：`uv run python -m pyagent.cli --web --port 8000`
> 说明：本文按当前代码（`src/pyagent/`）逐文件核对后编写，引用的行为均已在实际源码中确认。文中「注意」标注的是代码现状与 README/设计文档不一致、或容易误会的点。

---

## 0. 先用一句话理解它

pyagent 是一个「**一切皆插件 + 事件溯源**」的迷你 Agent 框架：

- **内核（kernel）**：自己实现的 Cordis 风格容器。`ctx.plugin()` 挂插件，插件里用 `ctx.provide()` 提供服务，用 `ctx.on()` 监听事件，所有副作用都记在所属 Fiber 的 effect 栈上，可逆、可回滚。
- **装配（config）**：启动时把几份 YAML patch 依次叠到一个**空条目列表**上，每个条目 = 一个插件模块 + 一段配置。
- **会话（session）**：只追加的事件日志 `Session.log` 是**唯一真源**。发给模型的 messages 永远由 `derive_messages()` 从日志实时推导，不另存一份。
- **驱动器（agent）**：`TurnLoop` 负责 `turn → step` 循环：取输入 → 拼系统提示 → 调 LLM 流式 → 把回答写进日志 → 执行工具 → 再调 LLM……
- **Web（server）**：FastAPI + SSE。浏览器发一条消息，后端把它推进 agent 的输入队列并立即返回 202；后续所有进展都以「会话事件」和「流式增量」通过 SSE 推送，前端自己把事件流折叠成对话界面。

---

## 1. 启动链路：`uv run python -m pyagent.cli --web --port 8000`

### 1.1 `uv run`

在 `pyagent/` 目录下执行，uv 用 `.venv`（Python 3.11）跑 `pyagent.cli` 模块，相当于 `python -m pyagent.cli --web --port 8000`。`pyproject.toml` 里 `packages = ["src/pyagent"]`，所以包从 `src/pyagent` 导入。

### 1.2 `cli.main()`（`src/pyagent/cli.py`）

1. `argparse` 解析参数：`--web` / `--task` / `--model` / `--provider` / `--host` / `--port` / `--dump-config`。
2. 没有 `--task` 时强制 `args.web = True`，调用 `asyncio.run(cmd_run(args))`。

### 1.3 `cmd_run()` 逐步做的事

| 步骤 | 代码 | 做了什么 |
|---|---|---|
| 1 | `_configure_logging()` | 配置 logging：控制台 + `当前工作目录/pyagent.log`，级别由 `PYAGENT_LOG_LEVEL` 控制（默认 INFO） |
| 2 | `bundles = ("base", "web")` | Web 模式只选两个 bundle（`config/bundles/base.yml`、`web.yml`） |
| 3 | `_boot_bundles(...)` → `config.boot.boot()` | 层叠配置 → 解析插件对象 → 逐个 `root.plugin(plugin, config)` 挂到内核 |
| 4 | `ctx.agents.create(CreateAgentOptions(session_id="main", options=AgentOptions(provider, model, max_parallel_tool_calls=4)))` | 创建会话 `"main"` + 一个 `TurnLoop`，以 `"main"` 为键注册进 `ctx.agents` |
| 5 | `ctx.web_server.runtime.set_session_id("main")` | 让 Web 运行时知道「当前会话/agent 是哪个」 |
| 6 | 覆盖 `ws.config` 的 host/port | 用 CLI 的 `--host` / `--port` 覆盖 web.yml 里的值 |
| 7 | `await ws.start()` | 惰性创建 FastAPI 应用，起 uvicorn 后台任务，返回 `http://127.0.0.1:8000` |
| 8 | `while True: await asyncio.sleep(3600)` | 主协程常驻；收到 KeyboardInterrupt/Cancelled 后 `await ws.stop()` |

模型名解析：`args.model or os.environ["DEEPSEEK_MODEL"] or "deepseek-flash"`；provider 同理默认 `"deepseek"`。

> **注意 1**：`--web` 模式实际只加载 `base + web` 两个 bundle，**不加载** `sandbox.yml`（沙箱 / 审批 / fs）。只有 `--dump-config` 用的是 `base + sandbox + web`。所以 Web 模式下：bash 工具直接在进程里 `create_subprocess_shell`，没有沙箱；`write_file` 走 pathlib（console 里 `ctx.try_resolve("fs")` 为 None）。详见 §7。
>
> **注意 2**：回环校验写在 `WebServerService.__init__`（构造时用 web.yml 的 `127.0.0.1` 检查）。CLI 是在构造**之后**直接替换 `ws.config` 的，因此如果传 `--host 0.0.0.0`，这一步并不会重新走构造校验。想让「非回环拒绝」真正生效，需要在 CLI 覆盖后也做检查或改造 `start()`。

### 1.4 配置层叠：`config/boot.py` + `config/patch.py` + `config/yaml_loader.py`

`compose(BootOptions)` 的输入顺序（后者覆盖前者）：

1. bundle 层：按 `options.bundles` 顺序读 YAML（`base.yml` → `web.yml`）
2. profile patch（`cordis.patch.yml`，CLI 当前没传）
3. `$HOME/.pyagent/cordis.patch.yml`（CLI 当前没传）
4. `--patch` overlay（CLI 当前没传）

每份 YAML 解析成若干 `Patch`（`insert` / 按 `id` 改 `config` / `disabled`）。`apply_patches([], patches)` 从**空数组**开始逐个应用，四条语义：

- `insert`：`- insert: [条目...]` 追加到根（或 `id` 指定的 group 的 config 列表），**插入后立即建索引**；
- 非 insert 必须带 `id`：按 `id` **整块替换** `config`（不是深合并）；
- `id` 命中但 `name` 不匹配 → warn 并跳过；
- 目标不存在 → warn 不失败。

当前两个 bundle 叠完后的条目顺序：

```
kernel  (pyagent.examples.kernel_plugin)   config {}
session (pyagent.session.plugin)           config {}
llm     (pyagent.llm.plugin)               config {provider: deepseek, model: deepseek-chat}
tools   (pyagent.tools.plugin)             config {mode: native}
agent   (pyagent.agent.plugin)             config {maxParallelToolCalls: 4, maxTurns: 20}
prompt  (pyagent.prompt.plugin)            config {}
skill   (pyagent.skill.plugin)             config {}
server  (pyagent.server.plugin)            config {host: 127.0.0.1, port: 8000}
web     (pyagent.examples.web_plugin)      config {dist: ./web/dist}
```

### 1.5 挂载插件：`boot()`

对每个未禁用条目：

1. `resolve_plugin(entry)`：`importlib.import_module(entry.name)`，优先取模块的 `default`，其次 `PLUGIN`，否则模块本身。
2. `root.plugin(plugin, entry.config)`（`kernel/context.py`）：
   - `normalize_plugin()` 把「函数 / 类 / 带 apply 的对象」统一成 `PluginSpec(name, inject, apply)`；
   - 若 `inject` 里声明的服务还没提供 → Fiber 置 `PENDING` 并登记为等待者；一旦该服务出现，`_notify_provided()` 会唤醒并加载它（依赖驱动，与条目顺序无关）；
   - 依赖满足 → `LOADING` → `apply(plugin_ctx, config)` → `ACTIVE`。apply 里抛错 → `FAILED`。
3. 每个插件 apply 时 `provides` 的服务：

| 插件 | inject | 提供的服务 / 注册的东西 |
|---|---|---|
| kernel_plugin（示例） | — | `kernel_ready = True`（占位） |
| session.plugin | — | `ctx.sessions = SessionsService(root=None)`（**纯内存，不写盘**） |
| llm.plugin | — | `ctx.llm = LlmService`，并注册 `DeepSeekAdapter`（路由 `"deepseek"`） |
| tools.plugin | — | `ctx.tools = ToolsService`，注册 5 个内置工具（read_file / write_file / bash / glob / grep） |
| agent.plugin | sessions, llm, tools | `ctx.agents = AgentRegistry`，并 `set_factory(...)` 接入 `TurnLoop` |
| prompt.plugin | — | `ctx.system_prompt = SystemPromptService`，加默认段落 `harness_identity`（"You are a helpful AI assistant."）和工具提供者 |
| skill.plugin | tools | `ctx.skills = SkillsService`，注册 `skill`、`create_skill` 两个工具，并监听 `agent/pre-step` 注入技能目录 |
| server.plugin | sessions, agents | `ctx.web_server = WebServerService`（内部创建 `WebRuntime`，开始监听事件） |
| web_plugin（示例） | web_server | `ctx.web_ui = {"dist": ...}`（占位） |

所有服务都存在同一个 `Context._services` dict 中，通过 `ctx.resolve("x")` / `ctx.x` / `ctx["x"]` 取用（双通道，配 `kernel/context.pyi` 存根）。

### 1.6 创建 `"main"` agent：`ctx.agents.create(...)`

`AgentRegistry.create()` 调插件里注册的工厂：

1. `_ensure_session(sessions, "main")` → `sessions.create("main")`：新建 `Session`（`root=None` → 无持久化）。
2. `TurnLoop(ctx, options, owner_ctx)`：
   - `self.ctx = ctx.scoped(self)`：给这个 agent 一个**作用域上下文**（`_scope_key` = agent 自身），之后 `agent.ctx.tools` 解析到的是绑定该 scope 的视图；
   - 初始化 `Inbox`、`phase = IdlePhase()`、`status = "idle"`。
3. `loop.attach_session(session)`，返回 `AgentHandle`。
4. 注册表 `_agents["main"] = loop`。之后 `rt.agent()` 就是 `ctx.try_resolve("agents").get("main")`。

此刻还没有任何一轮对话，`Session.log` 为空，浏览器 SSE 也只是空连接。

### 1.7 起 Web 服务：`WebServerService.start()`

1. `create_app(ctx, runtime, web_dist=pyagent/web/dist)`：创建 FastAPI，注册路由 `/api/prompt`、`/api/events`、`/api/session`、`/api/trace`、`/api/approval/{id}`、`/api/cancel`、`/`（返回 `web/dist/index.html`），挂载 `/assets` 静态目录。
2. `uvicorn.Server(config).serve()` 放进当前事件循环的后台任务。
3. `WebRuntime._listen()` 在构造时已挂好三条内核事件监听：
   - `session/event` → `bus.publish("session", event_to_dict(event))`
   - `agent/assistant-stream` → `bus.publish("assistant-chunk", {type, text})`
   - `approval/request`（waterfall）→ `ask_browser()`：推 `approval` 事件并等浏览器回答

启动完成。

---

## 2. 内核速览（读懂后面流程需要知道的 5 件事）

都在 `src/pyagent/kernel/`：

1. **Context / Fiber / effect**
   `ctx` 是服务容器，每个 `ctx` 归属一个 `Fiber`。`ctx.provide()`、`ctx.on()`、`ctx.effect()` 都会把 disposer 压进当前 fiber 的 effect 栈；`fiber.unload()` 时**逆序**执行。`scoped(key)` 会新建一个独立 fiber 的 scoped ctx —— 作用域内注册的东西随该 scope 卸载一起回卷（`TurnLoop` 用它做 agent 隔离）。
2. **事件五种派发**（`kernel/events.py`）：`emit`（同步不等待）、`parallel`、`serial`（遇 bail 值即停）、`bail`（同步短路）、`waterfall`（环绕中间件：监听者拿到 `(args..., next)`，不调 `next()` 即否决）。事件名先在全局 `event_registry` 注册，各模块在 import 时注册自己的事件。
3. **Service**：`Service` 基类的子类在 `__init__` 里 `provide` 自己；目前只有 `LlmService` 继承它，其余是普通类 + 插件里手动 `ctx.provide()`。
4. **Scope**：`ScopeKey` 是不透明对象（这里是 agent 实例本身），单层，不做多级继承。
5. **插件三形态**：函数 `(ctx, config)`、类（实例化）、带 `.apply(ctx, config)` 的对象。所有业务插件都是 `.apply` 对象并导出 `default`。

---

## 3. 一次对话：从点击「发送」到回答结束

下面以「用户发一句话，模型直接文字回答」为主线，然后插入「工具调用」分支（§4）和「取消」分支（§5）。每写一条日志都会触发 SSE —— 这就是前端看到的轨迹。

### 3.0 页面打开

- `GET /` → 返回 `web/dist/index.html`（Vite 产物）。
- 前端 `web/src/api.ts` 的 `EventStream` 打开 `EventSource('/api/events?since=0')`。
- `server/app.py:_sse_stream`：
  1. 先把 `sess.log` 里 `seq > since` 的历史事件以 `event: session` 补发（首次为空）；
  2. 然后 `rt.bus.subscribe()` 拿到一个 `asyncio.Queue`，循环 `await wait_for(q.get(), 15)`，15 秒没消息就发一次 `: ping` 心跳；断开时 `unsubscribe`。
- 如果页面刷新，前端会 `GET /api/session` 拿全量事件，用纯函数 `reducer.ts` 重新折叠成对话（会话在内存中，所以刷新不丢；**进程重启会丢**，见 §7）。

### 3.1 发送消息：`POST /api/prompt`

`server/app.py: post_prompt`：

```python
text = body["text"]
agent = rt.agent()                      # ctx.agents.get("main")
agent.followup(UserMessage(content=(TextBlock(text=text),)))
return JSONResponse({"status": "queued"}, 202)
```

`TurnLoop.followup → send(message, "next-turn", wakeup=True)`：

1. `inbox.push(message, "next-turn")`：进入「下一轮」队列；
2. `_emit("agent/inbox/inserted", self, message, None)`（进程内事件，不推 SSE）；
3. `wake()`：
   - 如果 agent 正在 `running` 相位 → 只把 `phase.wake_requested = True` **锁存**（等当前这一轮收敛后再起一轮）；
   - 否则 `_start_driver()`：把相位切到 `RunningPhase(abort=CancelToken(), turn=..., step=0)`，对外 `status` 从 idle → running（发 `agent/status` 事件），并 `loop.create_task(self.kick())`。

`post_prompt` 此时已经返回 202，HTTP 请求结束；真正干活的是后台任务 `kick()`。

### 3.2 `kick()` 主循环

```python
while await self.turn():
    pass
```

`turn()` 返回 `True` 表示「这一轮结束了但 inbox 里还有待处理输入，继续下一轮」。`kick` 的 `finally` 里把相位切回 `IdlePhase`，对外 status 回 idle；若期间有被锁存的 wake 且 inbox 仍有消息，则再调用 `wake()` 重放。

### 3.3 `turn()`：一个轮次

`agent/loop.py` 的 `turn()`：

1. **`session.append("turn/start", TurnStartData(turn=n))`**
   - `Session.append`：分配 `seq`、`time`，追加进 `log`，交给 `SurfaceManager.accept()` 更新「表面节点表」（turn/start 不是 surface 事件，被忽略），最后回调 `SessionsService._on_session_event` → `ctx.emit("session/event", session, event)`。
   - `WebRuntime.on_session_event` → `event_to_dict` → `bus.publish("session", ...)` → 所有 SSE 队列 → 浏览器。
   - 前端 reducer 对 `turn/start` 返回原数组（不影响对话视图，只在轨迹面板显示）。
2. **循环体：`while True:`**
   - 检查取消：`token.throw_if_aborted()`。
   - `pre_step(target, turn_no, step_no)`：
     - `inbox.claim(target)`：先取空 `next_step` 全部，若 `target == "next-turn"` 再弹出一条 `next_turn`（此时就是我们发的用户消息）；
     - 发 `agent/inbox/claimed`；
     - 跑 **`agent/pre-step` waterfall**，默认 continuation 是 `EnterDecision(messages=claimed)`。
       - 当前唯一的监听者是 **`SkillPlugin.on_pre_step`**（`skill/plugin.py`）：先 `await nxt()` 拿到默认决策，再扫描 `cwd/.dsh/skills/`，若存在可被模型调用的技能，比较会话里上一次注入的目录文本：不同则追加/替换一条 `UserMessage(source="injected")`，内容是 `<available_skills>…</available_skills>` 目录。这样模型在上下文里能看到「有哪些技能可调用」。
     - 返回 `PreStepDecision`（`reject` 则 `turn_ends = Blocked()` 直接结束；否则 `EnterDecision`）。
   - 若 `decision.messages` 为空：`phase.step == 0`（整轮就没输入）→ `turn_ends = Completed()` 返回，**不花模型调用**（★空轮次不调用模型）；否则（比如第 2 步只带工具结果）继续。
   - **`session.append("step/start", StepStartData(turn, step))`**，`phase.step = step_no`。
   - 调用 `step(decision, turn_no, step_no, tool_recovery)`（下面 §3.4）。
   - 无论成功失败，`finally` 都会 **`append("step/end")`**。
   - 若 `step_end` 非空且 `inbox.next_step` 为空 → 触发 **`agent/turn-stopping`** serial 事件（目前无监听者）→ `break`。
   - 若 `step_end` 为空（代表「还欠一次模型回应」，即刚跑完工具）→ `target = "next-step"`，继续下一轮 step。
3. **结束**：`except Cancelled` → `turn_ends = Aborted(reason)`；`except Exception` → `Errored(...)`；`finally` **必写 `session.append("turn/end", TurnEndData(turn, reason))`**（★ turn/end 任何路径都写）。
4. 返回：`inbox.has_pending` 为假 → `False`（回到 idle）；否则把 `phase.step = 0`、换新的 `CancelToken`、清 `wake_requested`，返回 `True`（紧接着开下一轮）。

至此，SSE 上已经依次出现：`turn/start` → `step/start`。

### 3.4 `step()`：一步里的 9 件事

`agent/loop.py` 的 `step()` 包在 `while True` 里，用于**重试**（重试不重跑 pre-step、不重复写 user 消息）。

| 序 | 动作 | 代码路径 |
|---|---|---|
| 1 | 构造本次调用的配置 `LlmCallConfig(provider, model)`，跑 **`agent/request` waterfall** 允许插件改路由/模型 | `step()` 开头 |
| 2 | `prepared = ctx.llm.prepare_call(config, signal)`：`find_adapter("deepseek")` → `LlmAdapter.prepare_call()` 解析模型能力、把默认值物化（`max_tokens`、`temperature`），返回 `PreparedLlmCall`（只能 dispatch 一次） | `llm/service.py`、`llm/adapter.py` |
| 3 | `signal.throw_if_aborted()`：已取消则什么都不提交 | — |
| 4 | `_reconcile_system()`：若有 `ctx.system_prompt`，调 `reconcile_system(session)` —— 组装系统提示（默认只有段落 `harness_identity` → `"You are a helpful AI assistant."`），与当前节点 0 比较；文本不同（首次一定不同）则以 `SurfaceReplace(0,0)` 追加 `system/message` 事件，使其成为「历史节点 0」；相同则**什么都不写**（保住前缀缓存） | `prompt/service.py` |
| 5 | **仅首次尝试**：把 `decision.messages` 逐条 `append("user/message", UserMessageData(message=msg))`（用户消息 + 可能的技能目录消息），`entered = True`；重试时跳过，避免重复 user | `loop.py` |
| 6 | `messages = session.derive_messages()`：从事件日志推导发给模型的完整历史 | `session/log.py` → `session/surface.py` |
| 7 | **流式调用**：建 `BlockAssembler`，取可见工具 schema（`ctx.tools.schemas(scope=self)`，scope 传入 agent 自身），构造 `StreamOptions(model, messages, tools, max_tokens, temperature, config=prepared.config, signal)`；`async for chunk in _stream_with_cancel(prepared.stream(options), signal)` | 见下 |
| 8 | 每个 chunk：`assembler.accept(chunk)`；`_emit("agent/assistant-stream", self, chunk)` → `WebRuntime.on_assistant_stream` 把 `TextDelta`/`ReasoningDelta` 转成 `bus.publish("assistant-chunk", {"type":"text"|"reasoning","text":...})` → 浏览器逐字渲染 | `llm/assembler.py` |
| 9 | 流结束后：`blocks, reason = assembler.finish()`；`append("assistant/message", AssistantMessageData(turn, step, message=AssistantMessage(blocks), stream=None))`；若已取消给消息打 `interrupted` | `loop.py` |

**流式内部**（`llm/service.py` → `llm/deepseek.py`）：

- `PreparedLlmCall.stream(options)` 校验只调用一次、`options.config == self.config`，然后调 `DeepSeekAdapter.stream(options)`。
- `LlmService.stream` 外面还套了一层 `llm/stream` waterfall（监听者可短路或改路由；适配器查找发生在终末 continuation —— 当前 `step()` 实际直接走的是 `prepared.stream()`，这层主要给外部消费者用）。
- `DeepSeekAdapter.stream`：
  - 组装 OpenAI Chat Completions 请求体：`to_openai_messages(messages)`（assistant 里的 `tool-call` 块转成 `tool_calls`；`tool` 角色的 `tool/result` 转成 `{"role":"tool","tool_call_id","content"}`）、`to_openai_tools(tools)`、`model`、`stream: true`、`stream_options.include_usage: true`、`max_tokens`、`temperature`；
  - `httpx.AsyncClient.stream("POST", "/chat/completions")`，逐行读 SSE 的 `data:`；
  - `_parse_chunk` 把每个 OpenAI chunk 归一成内部 `StreamChunk`：`reasoning_content` → `ReasoningDelta(index=0)`，`content` → `TextDelta(index=1)`，`tool_calls` → `ToolCallDelta(index=2+i, id, name, arguments_delta)`，`usage` → `UsageChunk(normalize_usage(...))`（`prompt_tokens` 减去 `prompt_cache_hit_tokens`）；
  - 结束时 yield `Finish(reason="stop")`。
- API key 优先级：构造参数 → 环境变量 `DEEPSEEK_API_KEY` → `pyagent/.env`（`deepseek.py` 自带迷你 dotenv 加载器）→ 空。

**流式收尾的三种分支**：

- 收到错误（流抛异常 / finish chunk 带 error / reason=error）→ `_handle_request_error_failure(failure)`：跑 `agent/request-error` waterfall，若监听者返回 `RetryAction(kind="retry")` 且重试次数 ≤10 → `continue` 重新调模型（不重写 user 消息）；否则 `append("assistant/attempt", ...)` 并返回 `Errored(failure)` → turn 结束为 error。
- 若 `signal.is_cancelled` → 返回 `Aborted(...)`。
- 正常：把 `blocks` 写入 `assistant/message`，然后看有没有工具调用。

**有没有工具调用**：

- 有 `type == "tool-call"` 的块 → `_run_tool_calls(...)`（§4），然后 `return None` —— 告诉 `turn()`「本步结束但还欠一次模型对工具结果的回应」，于是 `turn` 继续跑第 2 个 step。
- 没有 → 按 finish reason 返回 `Completed()` / `MaxTokens()`，`turn_ends` 记下，`turn()` 准备收尾（若 `_pending_max_tokens` 粘滞也会返回 `MaxTokens`）。

### 3.5 第二次 step（模型看到工具结果后的总结）

若第一步调用了工具，`turn()` 的循环再来一次，此时 `target = "next-step"`：

1. `pre_step("next-step", ...)`：`inbox.claim("next-step")` 取到空列表（工具结果不是通过 inbox 传的，它已经作为 `tool/result` 事件进了日志）；`agent/pre-step` waterfall 仍是技能目录逻辑，`decision.messages` 为空。
2. `phase.step` 已是 1，不会触发「空轮次跳过」。
3. `step()`：
   - `agent/request` → `prepare_call`（新的一次调用，新的 `PreparedLlmCall`）；
   - `reconcile_system`：系统提示文本没变 → 不写事件；
   - `entered=False` 且 `decision.messages` 为空 → 不写 user 消息；
   - `derive_messages()` 现在推导出：`[system, user, assistant(带 tool-call), tool(result), ...]`；
   - 流式得到最终文字回答 → `append("assistant/message", ...)` → 无工具调用 → 返回 `Completed()`。
4. `turn()` 收到非 None 的 `step_end` → `turn-stopping` → `break` → `finally` 写 `turn/end(Completed)`。
5. `turn()` 末尾 `has_pending` 为假 → 返回 False → `kick()` 结束 → 相位回 `IdlePhase`、status 回 idle。

### 3.6 一次纯文字对话在日志里长这样

| seq | 事件 | 说明 |
|---|---|---|
| 1 | `turn/start` | turn=1 |
| 2 | `system/message` | 节点 0（仅当系统提示文本变化时出现；首次必有） |
| 3 | `user/message` | 用户消息（或含技能目录的注入消息） |
| 4 | `step/start` | turn=1 step=1 |
| 5 | `assistant/message` | 助手完整消息（工具调用时含 tool-call 块） |
| 6 | `step/end` | |
| 7 | `turn/end` | reason: `completed` |

前端 `reducer.ts` 只看 `user/message`、`assistant/message`、`tool/call`、`tool/result` 四种事件折叠对话；其余事件进右侧「轨迹」面板。`derive_messages()` 只认 surface 事件（`system/message`、`user/message`、`assistant/message`、`tool/result`），按 `SurfaceManager.nodes` 顺序映射成模型消息。

---

## 4. 工具调用分支（以 `read_file` 为例）

承接 §3.4 末尾：`assistant/message` 带 `tool-call` 块，`step()` 调用 `_run_tool_calls(tool_calls, turn, step, tool_recovery)`。

### 4.1 组装 PlannedCall

对每个 `ToolCallBlock`（`id`、`name`、`arguments` JSON 字符串）：

- `args = json.loads(arguments)`（解析失败退化为 `{}`）；
- `execute(call)`：回调 `tools_svc.execute(name, args, call_id=..., agent=self, signal=..., session=..., turn, step, scope=self, runner=self._runner_record)`；
- `mode()`：回调 `tools_svc.execution_mode(definition, args, scope)` → `is_concurrency_safe(args)` 为 True 则 `parallel`，否则 `exclusive`。内置工具里：`read_file`、`glob`、`grep`、`skill` 是 parallel；`write_file`、`bash`、`create_skill` 是 exclusive。

### 4.2 并发调度 `run_calls()`（`tools/schedule.py`）

- 最多同时开 `max_parallel_tool_calls`（CLI 设为 4）个任务；
- 遇到 `exclusive` 且当前有在跑的任务 → 先 `gather` 等在跑的排空再启动（barrier）；
- 每个任务内部 `run_one`：调 `execute`，异常也折成错误 `ToolOutcome`（**工具失败是结果，不是异常**）；
- 结果按模型给出的顺序写回 `slots`，`commit_ready()` 只在**连续槽位**就绪时调用 `append_result` —— **严格按模型顺序提交** `tool/result`；
- 取消时：已启动的跑完/被取消，未启动的用 `synth_error("not started: cancelled")` 合成结果，保证「有 call 必有 result」。

### 4.3 单次工具执行：`ToolsService.execute` → 八段流水线

`tools/service.py: execute`：

1. `visible(scope).get(name)`：在可见工具集里找定义（被 `restrict` 过滤的工具等同不存在）→ 找不到直接返回 `is_error=True` 的 `ToolOutcome`；
2. 构造 `ToolRunContext(call_id, token, agent, signal, append, session, turn, step, ctx)`；
3. `execution_mode(...)` 先分类；
4. `runner("tool/call", run_ctx, definition, args)` → 回到 `TurnLoop._runner_record` → **`append("tool/call", ToolCallData(turn, step, call_id, name, arguments))`**（先记录再执行）→ SSE 推给前端，前端生成工具卡片；
5. `pipeline.execute(definition, args, run_ctx, scope, mode)`（`tools/pipeline.py`）：

| 段 | 做什么 | 当前实现 |
|---|---|---|
| 1 分类 | 决定 parallel/exclusive | 复用上层传入的 mode |
| 3 `tools/pre-execute` waterfall | 默认 `Allow`；监听者可返回 `allow/deny/cancel/ask` | 默认无监听者 → `Allow()`。若有人返回 `Ask`：`try_resolve("approval")` 为 None → 直接 `deny`（**fail-closed**） |
| 4 单调守卫 | 只能 deny 或弃权，按注册顺序 | 当前无守护卫 |
| 5 `tools/execute` around waterfall | 超时/重试/指标中间件，终末调用 `definition.execute(args, run_ctx)` | 无中间件，直接调工具体 |
| 6 工具体 | 如 `read_file` → `asyncio.to_thread(Path.read_text)` 返回 `{"path","content","bytes"}`；`bash` → `asyncio.create_subprocess_shell` + `wait_for(timeout)`；`write_file` → 若有 `ctx.fs` 走先读后改 + CAS，否则 pathlib 直写 | 见 `tools/builtin.py` |
| 7 `project_content` → `tools/post-execute` waterfall | 安装可见内容，监听者可 accept/block | `read_file` 有 `project_content` 返回文本块；post-execute 默认 `PostExecuteResult()` |
| 8 规范化 + `finalize_content` → emit `tools/result` | `output.render()` 渲染成 `[{"type":"text","text":...}]`，组装 `ToolOutcome(call_id, name, value, content, is_error, additional_contexts)` | 异常统一捕获为 `is_error=True` 的 outcome |

6. `run_calls` 的 `append_result` → **`append("tool/result", ToolResultData(turn, step, call_id, content, is_error))`** → SSE → 前端 reducer 按 `call_id` 把结果合并回工具卡片。
7. `_run_tool_calls` 返回 → `step()` 返回 `None` → `turn()` 进入第二次 step（见 §3.5），把 `tool/result` 通过 `derive_messages()` 交给模型。

**SSE 事件在工具调用时的顺序**：`assistant/message`（含 tool-call）→ `tool/call` → `tool/result` → `step/end` → `step/start` → `assistant/message`（最终回答）→ `step/end` → `turn/end`。

---

## 5. 取消

- 入口：前端点「取消」→ `POST /api/cancel` → `app.post_cancel` → `agent.cancel({"kind": "user"})`。
- `TurnLoop.cancel()`：清空 inbox（`keep_inbox=True` 可保留）；若相位是 running 则 `phase.abort.cancel(cause)`。
- `CancelToken` 是**协作式**的：首因胜出，`is_cancelled` 置真并唤醒 `wait()` 的等待者；不会像 `Task.cancel()` 那样在任意 await 点抛 `CancelledError`。
- 检查点：
  - `turn()` 循环里的 `token.throw_if_aborted()`；
  - 流式中的 `_stream_with_cancel`：把 `anext()` 与 `signal.wait()` 一起 `asyncio.wait(FIRST_COMPLETED)`，取消赢了就取消读取任务并 `aclose()` 源流；
  - 已输出的部分回答会 `append("assistant/message")` 并打 `interrupted=True`（`_maybe_mark_interrupted`）。
- `Cancelled` 被 `turn()` 捕获 → `turn_ends = Aborted(reason={"kind":"user"})` → `finally` 写 `turn/end(reason=aborted)` → `kick()` 结束回到 idle。
- 注意：`aborted_cancel_cause()` 会把非规范 cause 归一化成 `{"kind":"user"}`，保证日志可 JSON 序列化、可回放。

---

## 6. 审批往返（机制已实现，但 `--web` 默认未挂载）

审批只在加载了 `approval` 服务（如 `--dump-config` 的 `base+sandbox+web`，或自己把 `sandbox` bundle 加进 CLI）时才可用：

1. `Pipeline._ask_approval` 调 `approval.request(ApprovalRequest(subject, reason, call_id))`；
2. `ApprovalService.request`（`approval/service.py`）：
   - 先写 `approval/asked` 审计事件（非 surface，不进模型历史）；
   - 策略 `never` → 服务内短路为 `rejected`；
   - 否则跑 `approval/request` waterfall → `WebRuntime.ask_browser(req)`：
     - 生成 `future` 存进 `pending_approvals[id]`；
     - `bus.publish("approval", {id, subject, reason, call_id, requested_mode})` → SSE `event: approval` → 前端弹窗；
     - `await asyncio.wait_for(fut, 5*60)`，超时返回 `"unavailable"`；
   - 浏览器 `POST /api/approval/{id}` `{"outcome": "allowed-once"|"rejected"}` → `rt.answer_approval` → `fut.set_result(outcome)`；
   - 结果归一化为封闭四值：`allowed-once` / `rejected` / `cancelled` / `unavailable`，写 `approval/decided` 审计。
3. `Pipeline._ask_approval` **只有 `outcome == "allowed-once"` 才返回 allow**，其余全部 deny（fail-closed）。
4. 沙箱提权走 `approval/escalation.py: approve_escalation`：按封闭阶梯表提权、一次同意只对当次调用生效。

---

## 7. 需要知道的「代码现状 vs 文档」

| 点 | 现状 | 影响 |
|---|---|---|
| Web 模式加载哪些 bundle | `cli.py`: `("base","web")` | 没有 sandbox/approval/fs 服务：`bash` 无沙箱，`write_file` 不走 CAS，`Pipeline` 的 `ask` 分支因无 approval 服务一律 deny |
| 会话持久化 | session 插件 `config {}` → `root=None` → `SessionsService` 纯内存 | 页面刷新可恢复（内存里），**进程重启历史丢失**；想落盘可在 profile patch 里给 session 条目加 `root: D:/.../sessions` |
| 模型默认名 | CLI 默认 `deepseek-flash` / env `DEEPSEEK_MODEL` | `DeepSeekAdapter.resolve_model` 只识别 `deepseek-chat` / `deepseek-reasoner`，其他名字落到 `ModelCapability()` 默认值（128k / 4096），请求体里的 `model` 原样发送 |
| 系统提示 | prompt 插件只注册 `harness_identity` 一段；`render()` 只拼 sections | 实际发给模型的 system 消息就是 `"You are a helpful AI assistant."`；工具 schema 走请求的 `tools` 字段，不在 system 文本里 |
| 回环限制 | 校验在 `WebServerService.__init__`；CLI 之后覆盖 `ws.config` | `--host 0.0.0.0` 需在覆盖后再校验才拦得住 |
| `maxTurns` | `AgentOptions.max_turns` 已定义但 `turn()` 未使用 | 当前一轮用户消息可以无限 step，直到模型不再调用工具 |
| 技能目录 | `SkillPlugin` 靠 `session.cwd`，`Session` 没有 `cwd` 属性 | 回退为 `os.getcwd()`（即启动进程的工作目录） |
| 审批审计写入 | `ApprovalService._audit` 仅在 `bind_session` 后写入指定会话 | Web 模式没绑定，审计只 emit 事件不落会话日志 |

---

## 8. 从代码分层的角度看「职责边界」

- `kernel/` **不 import 任何业务模块**；业务模块之间**不互相 import**，只通过 `ctx.<service>`（`resolve` / `try_resolve`）协作。
- `agent/types.py` 只声明 `Agent` 协议（`followup`/`steer`/`inject`/`cancel`/`when_idle` 等）；`agent/loop.py` 的 `TurnLoop` 是唯一实现，插件只面向协议。
- 事件命名约定：`模块/动作`。会话事件（进 `Session.log`，SSE `session`）：`turn/start`、`turn/end`、`step/start`、`step/end`、`user/message`、`system/message`、`assistant/message`、`assistant/attempt`、`tool/call`、`tool/result`。进程内协调事件（不持久、不推 SSE）：`agent/*`、`tools/*`、`llm/stream`、`approval/*`、`fs/*`、`system-prompt/assemble`、`session/event`（广播用）、`internal/plugin-loaded|unloaded`。
- SSE 只有三种事件：`session`（完整会话事件 JSON）、`assistant-chunk`（流式文本/推理增量）、`approval`（审批请求）。

---

## 9. 每个 `.py` 文件的作用

路径均相对 `src/pyagent/`（测试在 `tests/`）。

### 9.1 入口与配置

| 文件 | 作用 |
|---|---|
| `__init__.py` | 包标记，只有版本号 |
| `cli.py` | 命令行入口：解析参数，`--dump-config` 打印层叠配置，`--task` 无 Web 跑一次，默认 `--web` 启动 boot → 建 agent → uvicorn |
| `config/__init__.py` | 导出 `boot` / `compose` / `BootOptions` / `BundleSpec` 等 |
| `config/types.py` | 配置数据模型：`BootOptions`、`BundleSpec`、`Entry`（id/name/config/disabled/group/origin）、`Patch`、`PatchOrigin` |
| `config/yaml_loader.py` | 读 YAML 文件 → `Patch` 列表；`ConfigError` |
| `config/patch.py` | `apply_patches`（插入/按 id 整块替换/name 断言/目标缺失只 warn）、`find_by_id`、`index_entries`、`check_duplicate_ids` |
| `config/boot.py` | `compose()` 四层层叠（bundle → profile → home → overlay）、`dump_config()` 带 `# origin:` 渲染、`resolve_plugin()` 导入插件、`boot()` 挂载到 kernel、`BootResult`（含 readiness/pending） |

### 9.2 内核 `kernel/`

| 文件 | 作用 |
|---|---|
| `kernel/__init__.py` | 导出内核公共类 |
| `kernel/types.py` | `Disposable`、`Plugin` 协议、`is_bailed` / `is_awaitable` / `is_async_iterable` 等判定 |
| `kernel/errors.py` | `CordisError`（带 code：SERVICE_NOT_FOUND / SERVICE_UNAVAILABLE / DUPLICATE_SERVICE / INACTIVE_EFFECT 等）、`ValidationError` |
| `kernel/fiber.py` | `Fiber` 六态状态机（pending/loading/active/failed/unloading/disposed）、`EffectSlot`/`EffectMeta`、`effect()`/`aeffect()` 收集 disposer、`unload()` 逆序回滚 |
| `kernel/scope.py` | `ScopeKey` 类型别名与 `Scope` 容器 |
| `kernel/service.py` | `Service` 基类：构造即 `ctx.provide(name, self)` |
| `kernel/events.py` | 全局 `event_registry`（事件名注册表，替代 TS 声明合并）、`EventsService`：`on/once` 注册监听（注册即 effect）、五种派发 `emit/parallel/serial/bail/waterfall`、`listeners_of` |
| `kernel/registry.py` | `PluginSpec`、`normalize_plugin()` 三形态归一、`validate_config()`（pydantic Config）、`RegistryService`（fiber 列表与等待者表） |
| `kernel/context.py` | `Context` 服务容器：`root/extend/scoped`、`resolve/try_resolve` 与 `ctx.x`/`ctx["x"]` 双通道、`provide`（注册即 effect + 通知等待者）、`plugin()` 挂载与依赖驱动加载/卸载、`effect/aeffect`、事件转发方法 |
| `kernel/context.pyi` | `Context` 的类型存根（为 `ctx.tools` 等属性提供 IDE 类型提示） |

### 9.3 会话 `session/`

| 文件 | 作用 |
|---|---|
| `session/__init__.py` | 导出 `SessionsService`、`Session` 及各事件数据类型 |
| `session/types.py` | 事件数据类型（TurnStart/End、StepStart/End、User/System/AssistantMessage、AssistantAttempt、ToolCall/Result）、`TurnEndReason` 封闭联合（Completed/Blocked/MaxTokens/Aborted/Errored）、`SurfaceReplace`、`SessionEvent` 信封；向 `event_registry` 注册全部会话事件名；`SURFACE_EVENT_TYPES` |
| `session/log.py` | `Session`：只追加日志 `log`、`append()`（校验 surface_op、分配 seq、更新 surface、enqueue 持久化、回调广播）、`derive_messages()` 委托 SurfaceManager |
| `session/surface.py` | `SurfaceManager`：维护参与历史的节点序号 `nodes`，增量推导模型消息（纯追加 O(新增)，replace 整表重建）；`derive_event_message()` 把四类 surface 事件转成模型消息（`tool/result` → `ToolResultMessage`） |
| `session/service.py` | `SessionsService`（`ctx.sessions`）：`create/get/open/remove`、`append`、`flush/flush_all/close_all`、`list_ids`；`open()` 从磁盘恢复并做崩溃修复；注册 `session/event` 事件 |
| `session/persistence.py` | `JsonlPersistence`：`<root>/<encoded-id>/session.v1.jsonl`，session id 路径转义、事件↔JSON 序列化（`event_to_dict`、`_to_jsonable`）、异步写队列、撕裂尾处理 |
| `session/repair.py` | `open_turn_closers()`：崩溃恢复时给「有 turn/start 无 turn/end」补合成 turn/end（aborted+interrupted），给「有 tool/call 无 tool/result」补错误 result |
| `session/errors.py` | `SessionCorruptedError` / `SessionFormatError` / `SessionLockedError` |

### 9.4 LLM `llm/`

| 文件 | 作用 |
|---|---|
| `llm/__init__.py` | 导出消息/块/Chunk/服务等公共类型 |
| `llm/types.py` | 消息（`UserMessage`/`SystemMessage`/`AssistantMessage`/`ToolResultMessage`）、内容块（Text/Reasoning/ToolCall/Image）、流式 `StreamChunk` 联合（BlockStart/TextDelta/ReasoningDelta/ToolCallDelta/BlockEnd/UsageChunk/Finish）、`LlmCallConfig`、`StreamOptions`、`ModelCapability`、`TokenUsage`、`LlmFailure`、`RetryPolicy/DEFAULT_RETRY` |
| `llm/errors.py` | `LlmError`（携带 `LlmFailure`）、`SnapshotError`/`INVALID_PREPARED_CALL` 等 |
| `llm/adapter.py` | `LlmAdapter` 基类（必实现 `stream`；`prepare_call` 物化默认值、返回 `PreparedLlmCall` 且限制只能 dispatch 一次）、`PreparedLlmCall` |
| `llm/service.py` | `LlmService`（`ctx.llm`）：`register_adapter`（原子、经 effect 可注销）、`find_adapter`、`prepare_call`、`stream()`（`llm/stream` waterfall、错误折成终末错误 Finish）、`_normalize_error`（HTTP 状态 → RATE_LIMIT/SERVER/TIMEOUT/TRANSPORT… 分类） |
| `llm/assembler.py` | `BlockAssembler`：按 index 归位交错的 delta，组装出 `TextBlock/ReasoningBlock/ToolCallBlock`，记录 `reason/error/usage` |
| `llm/deepseek.py` | `DeepSeekAdapter`：读 `.env` 的迷你加载器、OpenAI 兼容 `/chat/completions` 流式请求、`sse_lines`、`_parse_chunk`（reasoning=0 / text=1 / tool=2+i）、`normalize_usage`（减缓存命中）、`to_openai_messages`、`to_openai_tools`、`assistant_from_blocks` |

### 9.5 Prompt `prompt/`

| 文件 | 作用 |
|---|---|
| `prompt/__init__.py` | 导出服务与类型 |
| `prompt/types.py` | `PromptSection`（name/order/text/complete/interpolate）、`ContextSection`、`PromptContext`、`PromptAssembly`、`ToolProviderResult`、`MultipleCompleteSectionsError`、默认 order 常量 |
| `prompt/assembler.py` | `sort_sections`、`check_complete`（complete 段独占，冲突抛错）、`interpolate`（`{{var}}` 插值，未定义保留原文）、`render`、`render_context`、`join_context_sections` |
| `prompt/service.py` | `SystemPromptService`（`ctx.system_prompt`）：`section/context/tools/variable` 四类注册（scope 同名遮蔽 global）、`assemble/render`、**`reconcile_system()`**（把系统提示同步为会话历史节点 0，文本相同不写事件，变化用 `SurfaceReplace(0,0)` 原地替换） |
| `prompt/plugin.py` | 注册 `SystemPromptService`、加默认 `harness_identity` 段落、注册从 `ctx.tools` 取 schema 的工具提供者 |

### 9.6 工具 `tools/`

| 文件 | 作用 |
|---|---|
| `tools/__init__.py` | 导出 `ToolsService`、`Pipeline`、`run_calls/PlannedCall`、各类型 |
| `tools/types.py` | `ToolDefinition`（name/description/parameters/execute/output/project_content/finalize_content/is_concurrency_safe/timeout_ms）、`ToolOutputDefinition`、`ToolRunContext`、`ToolOutcome`、pre-execute 决策（`Allow/Deny/Ask/Cancel`）、守卫结果（`GuardDeny/GuardAbstain`）、post-execute 结果（`Accept/Block/PostExecuteResult`）、`new_call_id/new_execution_token` |
| `tools/registry.py` | 作用域化注册表：全局层 + 各 scope 层 + 父链（近祖遮远祖）、`register`（同层重名报错、经 effect 注册）、`restrict(allow/deny)`、`visible()`、`schemas()`、`all_names()` |
| `tools/service.py` | `ToolsService`（`ctx.tools`）：`scoped_view(scope)`（返回绑定 scope 的 `ScopedToolsView`）、`register/restrict/guard`、`visible/schemas/get`、`execution_mode`、`execute()`（可见性检查 → 建 `ToolRunContext` → 分类 → 记 `tool/call` → 进流水线） |
| `tools/pipeline.py` | 八段流水线 `Pipeline.execute`：pre-execute waterfall、`ask` 时的 fail-closed 审批、单调守卫、execute around waterfall（终末调工具体）、project_content、post-execute、内容规范化与 `tools/result` 事件 |
| `tools/schedule.py` | 并发调度：`PlannedCall`、`GroupOutcome`、`run_calls()`（滚动并发池、exclusive barrier、按模型顺序提交、abort 补合成结果） |
| `tools/builtin.py` | 五个内置工具：`read_file`（异步读、有 project_content）、`write_file`（有 `ctx.fs` 时走先读后改+CAS，否则 pathlib）、`bash`（子进程 shell、可超时、exclusive）、`glob`、`grep`（最多 200 条命中、5000 字截断）；`register_builtin_tools()` |
| `tools/plugin.py` | 注册 `ToolsService` + 五个内置工具 |

### 9.7 Agent `agent/`

| 文件 | 作用 |
|---|---|
| `agent/__init__.py` | 导出 `Agent` 协议、`AgentRegistry`、`TurnLoop`、类型 |
| `agent/types.py` | `Agent` 协议、`AgentOptions`/`CreateAgentOptions`/`AgentHandle`、`Phase` 三态（`IdlePhase`/`MaintenancePhase`/`RunningPhase`）、`RejectDecision`/`EnterDecision`、`RetryAction`、事件数据类；注册全部 `agent/*` 事件名 |
| `agent/inbox.py` | `Inbox` 两个槽位（`next_turn`/`next_step`）：`push`、`claim`（先取 next_step 全部，再按 target 弹一条 next_turn）、`has_pending`、`clear` |
| `agent/cancel.py` | `CancelToken`（协作式取消：首因胜出、`wait()`、`throw_if_aborted()`）、`Cancelled` 异常、`aborted_cancel_cause` 归一化 |
| `agent/loop.py` | `TurnLoop`：`send/followup/steer/inject/cancel/when_idle`、`wake()` 锁存、`_start_driver()`、`kick()`、`turn()`（turn/pre-step/step 循环、四类终态、`turn/end` 必写、失败补工具结果）、`step()`（路由、prepare、系统提示、user 落盘、derive、流式、重试、assistant 落盘、工具调用）、`pre_step()` waterfall、`_run_tool_calls()`、`_stream_with_cancel()` 等 |
| `agent/plugin.py` | 注册 `AgentRegistry`（`ctx.agents`）并接入 `TurnLoop` 工厂：创建时确保会话存在，dispose 时取消轮次、卸载作用域、从注册表移除 |
| `agent/registry.py` | `AgentRegistry`（`ctx.agents`）：工厂注册、`create/get/register/remove/all`、`with_initiator/current_initiator/require_initiator`（contextvars 记录发起者） |

### 9.8 审批 `approval/`

| 文件 | 作用 |
|---|---|
| `approval/__init__.py` | 导出审批服务、类型、提权函数 |
| `approval/types.py` | 封闭四值常量（`allowed-once/rejected/cancelled/unavailable`）、`ApprovalRequest`、`ApprovalDecision`、`normalize_outcome`、`ApprovalPolicy`、提权阶梯常量 |
| `approval/service.py` | `ApprovalService`（`ctx.approval`）：会话级策略 `set/get_policy`、`request()`（写 asked 审计 → `never` 短路 → `approval/request` waterfall → 归一化 → 写 decided 审计，永不抛错）、`ask()`、`bind_session()` |
| `approval/escalation.py` | `approve_escalation()`：沙箱模式提权审批（阶梯封闭、一次同意只对当次生效） |
| `approval/plugin.py` | 注册 `ApprovalService` 并应用配置策略（`ask`/`never`） |

### 9.9 文件系统 `fs/`

| 文件 | 作用 |
|---|---|
| `fs/__init__.py` | 导出 fs 服务与类型 |
| `fs/types.py` | `FsTarget`（absolute_path/display_path/target_key）、读写意图（`CreateIfAbsent`/`ReplaceIfVersion`/`FsEditIntent`）、观测（`Present(version)`/`Absent`）、`ReadOptions/ReadResult/WriteResult/FsEntry/FsStat`、`FsError` 错误码、`version_of`（内容哈希版本） |
| `fs/observation.py` | `ObservationPolicy`：按 owner（通常是 session，`WeakKeyDictionary`）记录「读过/看见过什么」；`write_intent()`（没读过→createIfAbsent，读过→CAS）、`edit_intent()`（没读过→`FS_NOT_OBSERVED`） |
| `fs/service.py` | `FsService` 抽象接口；`LocalFsService`（read/write/edit/list/stat，O_EXCL 创建、版本 CAS 写/编辑，并把 `fs/*` 事件挂到观测策略）；`SandboxFsService`（写前查 `ctx.sandbox_policy`：read-only 或越界拒绝） |
| `fs/plugin.py` | 根据配置 `sandbox: true/false` 注册 `SandboxFsService` 或 `LocalFsService` |

### 9.10 沙箱 `sandbox/`

| 文件 | 作用 |
|---|---|
| `sandbox/__init__.py` | 导出沙箱服务与类型 |
| `sandbox/types.py` | `SandboxMode` 三值、`SandboxPolicy`、`ConfinedArgv`、`SandboxUnavailableError`、`writable_roots`/`is_within_roots` 路径规范化与判定 |
| `sandbox/backends.py` | 沙箱后端抽象与平台选择链（Linux bwrap / macOS / Windows ACL 等）、改写 argv、功能性探针；**失败抛错绝不降级** |
| `sandbox/service.py` | `SandboxService`（`ctx.sandbox`，`confine(argv, policy)` 逐个后端尝试，无可用后端抛 `SandboxUnavailableError`）；`SandboxPolicyService`（`ctx.sandbox_policy`，默认模式 + 会话级覆盖 + `resolve()` 解析策略） |
| `sandbox/win_acl.py` | Windows 受限令牌沙箱（ctypes 调 `CreateRestrictedToken` + capability SID + Low integrity，`CreateProcessAsUserW` 启动受限进程） |
| `sandbox/plugin.py` | 注册 `sandbox_policy` 与 `sandbox` 两个服务 |

### 9.11 技能 `skill/`

| 文件 | 作用 |
|---|---|
| `skill/__init__.py` | 导出技能服务与类型 |
| `skill/types.py` | `SkillSummary/SkillDefinition/SkillCandidate`、`SkillProvider` 协议、`is_skill_name` 等校验 |
| `skill/frontmatter.py` | 解析 `SKILL.md` 的 YAML frontmatter（name/description/when-to-use/disable-model-invocation/user-invocable） |
| `skill/filesystem.py` | `FilesystemSkillProvider`：扫描 `<project_root>/.dsh/skills/` 下目录形态 `name/SKILL.md` 与单文件形态 `name.md`，`find_project_root()`、`PROJECT_SKILLS_DIR` |
| `skill/registry.py` | `SkillsService`（`ctx.skills`）：多 provider 合并、scope 遮蔽、`snapshot()` 列目录候选、`get(name)` 取全文（每次现读，不缓存） |
| `skill/render.py` | 渲染 `<available_skills>` 目录消息与 `<skill_content>` 加载结果 |
| `skill/tool.py` | 两个工具：`skill({name})` 按需加载正文；`create_skill({name, description, when_to_use, content})` 写入 `<project>/.dsh/skills/<name>/SKILL.md`（重名/非法名校验） |
| `skill/plugin.py` | 注册 `ctx.skills`、注册两个工具、监听 `agent/pre-step` 注入/替换技能目录（目录变化或首次才追加） |

### 9.12 Web 服务 `server/`

| 文件 | 作用 |
|---|---|
| `server/__init__.py` | 导出 `WebServerService/WebServerConfig/WebRuntime/create_app/format_sse` 等 |
| `server/sse.py` | `format_sse()` / `format_heartbeat()`；`EventBus` 多订阅者广播（`subscribe/unsubscribe/publish`，基于 `asyncio.Queue`） |
| `server/runtime.py` | `WebRuntime`：当前会话/agent 的查找、`_listen()` 接线（`session/event`→总线、`agent/assistant-stream`→chunk、`approval/request`→浏览器）、`trace()`（`derive_messages()` 快照）、`ask_browser()`（5 分钟超时 → unavailable）、`answer_approval()` |
| `server/app.py` | `create_app()`：全部 HTTP 路由（`/api/prompt` 202 入队、`/api/events` SSE、`/api/session`、`/api/trace`、`/api/approval/{id}`、`/api/cancel`、`/` 与 `/assets` 静态）、1MB 请求体限制、`_sse_stream`（先补 `since` 之后基线，再推增量，15s 心跳）、404 JSON |
| `server/service.py` | `WebServerService`（`ctx.web_server`）：回环 host 校验、`route()`（注册即 effect）、`create_app()` 惰性建应用、`start()`（uvicorn 后台任务）/`stop()` |
| `server/plugin.py` | 注册 `web_server` 服务（host/port/agent_id，默认 `web_dist=pyagent/web/dist`） |

### 9.13 示例插件 `examples/`

`examples/*_plugin.py` 共 11 个：`kernel_plugin`、`llm_plugin`、`prompt_plugin`、`tools_plugin`、`agent_plugin`、`session_plugin`、`approval_plugin`、`fs_plugin`、`sandbox_plugin`、`server_plugin`、`web_plugin`。
都是 M2 阶段用来验证「配置层叠 + 插件挂载」的最小占位插件（提供 `kernel_ready`、`web_ui` 之类的占位服务）。其中 **`kernel_plugin` 和 `web_plugin` 仍被 `base.yml` / `web.yml` 真正加载**，其余已是历史示例。

### 9.14 测试 `tests/`（v0 共 13 个文件）

| 文件 | 覆盖模块 |
|---|---|
| `test_kernel.py` | Fiber 六态、插件三形态、依赖驱动 pending/重载、逆序回滚、五种事件派发 |
| `test_config.py` | 空根 + bundle 层叠、整块替换、`--dump-config` 与 boot 一致 |
| `test_session.py` | 追加/推导、SurfaceReplace、崩溃恢复、路径安全、JSONL 往返 |
| `test_llm.py` | StreamChunk、块组装、usage 减缓存、适配器原子注册、`prepare_call` 只能一次、waterfall、DeepSeek 流回归 |
| `test_prompt.py` | 排序、遮蔽、complete、节点 0、变量插值 |
| `test_tools.py` | 作用域可见集、restrict、八段流水线顺序、按序提交、abort 补结果 |
| `test_agent.py` | 基础/多步轮次、取消、唤醒锁存、作用域隔离、重试不重复 user |
| `test_approval.py` | 四值收敛、只放行 allowed-once、never 短路、审计成对、提权阶梯 |
| `test_fs.py` | 未读编辑 `FS_NOT_OBSERVED`、O_EXCL、CAS 冲突、沙箱拒绝 |
| `test_sandbox.py` / `test_sandbox_win.py` | 三模式、无后端 fail-closed、探针、Windows 受限令牌 |
| `test_skill.py` | frontmatter、目录/单文件、scope 遮蔽、`skill` 加载、`create_skill` 写入/校验、目录注入 |
| `test_server.py` | `/api/prompt` 202、审批往返/超时、SSE `since` 基线、`/api/session`、`/api/trace`、chunk 转发、回环限制 |

---

## 10. 读源码推荐顺序

1. `cli.py` → `config/bundle/*.yml` → `config/boot.py`（知道哪些插件被加载、提供什么服务）
2. `kernel/context.py` + `kernel/fiber.py` + `kernel/events.py`（一切运行机制的地基）
3. `session/log.py` + `session/surface.py`（「事件日志 → 模型历史」怎么推导）
4. `agent/loop.py` 的 `turn()` 与 `step()`（一次对话的骨架，对应本文 §3）
5. `llm/service.py` → `llm/adapter.py` → `llm/deepseek.py` → `llm/assembler.py`（一次模型调用）
6. `tools/service.py` → `tools/schedule.py` → `tools/pipeline.py` → `tools/builtin.py`（工具调用，对应 §4）
7. `server/app.py` → `server/runtime.py` → `server/sse.py`（事件怎么到浏览器）
8. 按需再看 `approval/`、`fs/`、`sandbox/`、`skill/`、`prompt/`

调试建议：启动后打开 `http://127.0.0.1:8000` 右侧「轨迹」面板，发一条消息，对照 §3.6 的事件顺序看；再用 `curl http://127.0.0.1:8000/api/trace` 看模型此刻收到的 `derive_messages()` 结果。
