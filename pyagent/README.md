# pyagent

从零自研的 **Python AI 智能体（agent harness）** —— 参照 DeepSeek Harness（dsh）的设计，用来学习「一切皆插件 + 事件溯源 + fail-closed」。

- **后端**：Python 3.11 + pydantic + httpx + FastAPI/uvicorn（`src/pyagent/`）
- **前端**：Vue 3 + TypeScript + Vite（`web/`）
- **包管理**：uv（`uv sync` / `uv run ...`）
- **设计规格**：`specs/`（13 份：总纲 + 12 模块）

---

## 1. 目录结构

```
pyagent/
├── src/pyagent/
│   ├── kernel/      内核：Context / Service / Fiber / effect / 五种事件派发
│   ├── config/      配置装配：空根 + 有序 patch 层叠（bundles/ 三个内置 bundle）
│   ├── session/     会话日志：只追加事件、Surface 投影、JSONL 持久化、崩溃恢复
│   ├── llm/         LLM 适配器 seam：StreamChunk 协议、DeepSeek 适配器、块组装
│   ├── prompt/      提示词：段落组装、系统提示作为历史节点 0
│   ├── tools/       工具：作用域注册表 + 八段执行流水线 + 并发调度
│   ├── agent/       智能体：Agent 协议 + TurnLoop（turn/step 循环、唤醒闩存）
│   ├── sandbox/     沙箱：改写 argv、逐平台后端、功能性探针
│   ├── approval/    审批：封闭四值（只有 allowed-once 放行）、fail-closed
│   ├── fs/          文件系统：先读后改 + 版本 CAS
│   ├── skill/       技能：目录注入 + skill 加载 + create_skill 自动创建
│   ├── plan/        计划模式：/plan 命令 + exit_plan_mode 工具 + 方案评审闸门
│   ├── subagent/    子代理：spawn/fork 委派 + 控制工具 + 血缘 + 摘要回传
│   ├── projects.py  多项目：p1/p2 自增 + 懒加载 A/B + 并行 + 恢复
│   ├── server/      FastAPI + SSE 的 Web 服务
│   └── cli.py       命令行入口（python -m pyagent.cli）
├── tests/           pytest 测试（258 条）
├── web/             Vue 3 + Vite 前端（reducer + SSE + UI）
├── specs/           设计规格（13 份）
├── .env             本机密钥（已 gitignore，不入库）
├── .env.example     密钥模板
└── CLAUDE.md        开发规范
```

### 模块与服务地图

| 模块 | `ctx.*` 服务 | 一句话职责 |
|---|---|---|
| kernel | — | Context / Service / Fiber / effect / 事件（emit/parallel/serial/bail/waterfall） |
| config | `ctx.boot` | 读 YAML + 多层 patch → 条目树 → 挂载 |
| session | `ctx.sessions` | 只追加日志、`derive_messages()` 推导、JSONL 持久化、崩溃恢复 |
| llm | `ctx.llm` | 适配器注册、`prepare_call()`、`llm/stream` waterfall、DeepSeek 适配器 |
| prompt | `ctx.system_prompt` | 段落/上下文/工具/变量注册、`reconcile_system()`（节点 0） |
| tools | `ctx.tools` | 作用域注册表、八段流水线（pre-execute → 守卫 → execute → post-execute） |
| agent | `ctx.agents` | `Agent` 协议 + `TurnLoop`（turn/step 循环、取消、唤醒闩存、重试） |
| sandbox | `ctx.sandbox` / `ctx.sandbox_policy` | 三模式、改写 argv、探针、无后端 fail-closed |
| approval | `ctx.approval` | 封闭四值、策略 `never` 短路、审计事件、提权阶梯 |
| fs | `ctx.fs` | 先读后改（未读编辑 → `FS_NOT_OBSERVED`）、O_EXCL、版本 CAS |
| skill | `ctx.skills` | 目录注入（`<available_skills>`）、`skill` 加载、`create_skill` 自动创建 |
| plan | `ctx.plan_mode` | 计划模式：`/plan` 命令、`plan/mode` 事件、`exit_plan_mode` 工具、写工具闸门 |
| subagent | `ctx.subagents` | 子代理：spawn/fork 委派、`send_message`/`interrupt_agent`/`list_agents`、血缘目录、结算摘要回传 |
| projects | `ctx.projects` | 多项目：p1/p2 自增、每项目一组 A/B（懒加载）、项目间写隔离、并行、重启恢复 |
| server | `ctx.web_server` | 路由、SSE、审批往返、回环限制 |

---

## 2. 环境与准备

### 前置

- **uv**（管理 Python 3.11）：`uv venv --python 3.11`（仓库已带 `.venv`，可跳过）
- **Node 24 + npm 11**（只在构建前端时需要）

### 安装依赖

```bash
cd pyagent
uv sync                 # 同步 Python 依赖到 .venv
```

### 设置 DeepSeek API Key（三选一，优先级从高到低）

1. **`.env` 文件（推荐）** —— 本机配置，已被 `.gitignore` 忽略，永不入库：

   ```bash
   cp pyagent/.env.example pyagent/.env    # 若还没有 .env
   # 编辑 pyagent/.env：填 DEEPSEEK_API_KEY=sk-...
   ```

   `DeepSeekAdapter` 启动时会自动读取 `pyagent/.env`（迷你加载器，不引依赖）。

2. **环境变量**：

   ```powershell
   # PowerShell
   $env:DEEPSEEK_API_KEY = "sk-..."
   ```

   ```bash
   # bash
   export DEEPSEEK_API_KEY="sk-..."
   ```

3. **`DEEPSEEK_BASE_URL`** 可选（默认 `https://api.deepseek.com`）。

> 读取优先级：显式 `api_key` 参数 → 环境变量 → `pyagent/.env` → 空。
> 安全提醒：既不要把 key 提交进 git，也不要把 `.env` 外传；用完后可在 DeepSeek 控制台轮换。

---

## 3. 启动项目

所有命令在 `pyagent/` 目录下执行（`--model` / `--provider` / `--host` / `--port` 可选）。

### 3.1 一次性任务（headless，不开 Web）

```bash
uv run python -m pyagent.cli --task "用 read_file 读 pyproject.toml，告诉我项目名"
```

### 3.2 启动 Web 服务（默认模式）

```bash
uv run python -m pyagent.cli --web --port 8000
# → http://127.0.0.1:8000  (agents=A,B)
```

打开浏览器即可对话。**`--web` 会加载 `base + sandbox + web` 三个 bundle**（沙箱 / 审批 / 文件系统全部生效）。
默认启动 **两个智能体 A（文档）与 B（编码）**，页面右上角可切换；工作区在 `--workspace`（默认 `./workspace`，各建 `A/`、`B/` 子目录）。
会话持久化到 `./sessions/`（`base.yml` 的 `session.root`）；日志写 `pyagent.log`。

```bash
# 指定工作区
uv run python -m pyagent.cli --web --port 8000 --workspace ./my-ws
```

`--task` 仍是单智能体（`main`），模型用 `--model` / `DEEPSEEK_MODEL`；默认 `deepseek-flash`。

### 3.2.1 多智能体（A / B）

`--web` 启动时按 `src/pyagent/agent_profiles.py` 的 `PROFILES` 建两个智能体：

| 项 | A（文档/文件智能体） | B（编码智能体） |
|---|---|---|
| 模型 | `deepseek-chat` | `deepseek-reasoner` |
| 工作目录 | `<workspace>/A` | `<workspace>/B` |
| 可见工具 | `read_file`、`write_file`、`glob`、`grep`、`skill`、`create_skill`、`exit_plan_mode` | 再加 `bash` |
| 系统提示 | 角色段（scoped，仅该 agent 可见） | 角色段（scoped） |
| 沙箱 / 审批 | `workspace-write`（写根 = 自己的 cwd） | 同左；`ask_tools` 里的工具走审批 |

> `allow` 白名单是**穷举的、会遮蔽全局工具**：`exit_plan_mode`（计划模式退出工具）必须写进每个 agent 的 `allow`，否则模型看不到、也调不出它，计划模式就永远无法提交评审。

页面头部下拉切换「智能体 A / B」：切换时前端会从 `/api/session?agent=` 重新拉该 agent 的会话并过滤 SSE 事件（互不串台）。
审批弹窗会显示「来自 A / B」。

### 3.3 查看层叠后的配置

```bash
uv run python -m pyagent.cli --dump-config
```

（与真实启动走同一条 `compose()` 代码路径，输出带 `# origin:` 来源注释）

### 3.4 回环限制

Web 服务只允许绑定 `127.0.0.1` / `localhost`；`--host 0.0.0.0` 会被**拒绝启动**（防暴露到网络）。

---

## 4. 编译前端

首次需要安装前端依赖：

```bash
cd pyagent/web
npm install
```

- **开发**：`npm run dev`（Vite dev server；`/api` 代理到 `127.0.0.1:8000`）
- **构建**（产物供后端 `/` 静态服务）：

  ```bash
  npm run build          # → web/dist/
  ```

  构建后重启 `uv run python -m pyagent.cli --web`，打开 `http://127.0.0.1:8000` 即加载新前端。

- **前端测试**（vitest，6 条 reducer 折叠测试）：

  ```bash
  npm test
  ```

> `web/node_modules/` 与 `web/dist/` 已 `.gitignore`，不入库。

---

## 5. 每个功能的测试方法

### 5.1 单元测试总览

```bash
cd pyagent
uv run pytest -q                          # 全量（220 passed）
uv run pytest tests/test_agent.py -v      # 单个文件（-v 显示每条名字）
uv run pytest -k test_wake_latch          # 按名字过滤
uv run pytest tests/test_agent.py::test_basic_turn   # 单条
```

### 5.2 逐模块测试表

| 模块 | 测试文件 | 条数 | 关键验证点 |
|---|---|---|---|
| kernel | `tests/test_kernel.py` | 31 | 三形态插件挂载、依赖驱动 pending/重载、逆序回滚、五种事件派发 |
| config | `tests/test_config.py` | 15 | 空根 + 三 bundle、四层层叠、整块替换、`--dump-config` 与 boot 一致、删 llm 后 agent pending |
| session | `tests/test_session.py` | 24 | 追加/推导、空消息跳过、`SurfaceReplace`、`ignorable` 拒绝、崩溃恢复、路径安全、100 事件往返逐字节一致 |
| llm | `tests/test_llm.py` | 31 | StreamChunk 顺序、块组装、usage 减缓存、注册原子性、`prepare_call` 只能一次、waterfall 短路/改路由、DeepSeek 真实流回归 |
| tools | `tests/test_tools.py` | 23 | 作用域可见集、`restrict`、八段流水线顺序、审批 fail-closed、单调守卫、按序提交、参数不可改写、abort 补结果 |
| agent | `tests/test_agent.py` | 17 | 基础/多步/空轮次、max-tokens 粘滞、取消、唤醒闩存、作用域隔离/回卷、契约可替换、turn/end 必写、重试不重复 user |
| sandbox | `tests/test_sandbox.py` | 17 | 三模式、无后端 fail-closed、功能性探针、`enforcement`、`--unshare-pid`、路径规范化 |
| approval | `tests/test_approval.py` | 16 | 四值收敛、只放行 `allowed-once`、`never` 短路、审计成对、提权阶梯/一次生效/同模式免审 |
| fs | `tests/test_fs.py` | 13 | 未读编辑 `FS_NOT_OBSERVED`、O_EXCL 不覆盖、CAS 冲突、沙箱只读/越界拒绝、owner 隔离 |
| prompt | `tests/test_prompt.py` | 17 | 排序、遮蔽、complete 独占/冲突、同文本不追加、节点 0、context 不进前缀、变量插值 |
| skill | `tests/test_skill.py` | 29 | frontmatter 解析、目录/单文件两种形态、rank 去重、scope 遮蔽、`skill` 加载、`create_skill` 写入/重名/越界、目录注入与替换 |
| server | `tests/test_server.py` | 27 | `/api/prompt` 202、审批 HTTP 往返/超时 unavailable、`since` 基线、`/api/session`、`/api/trace`、`/api/agents`、agent 参数、`assistant-chunk` 转发、回环限制 |
| approval gate | `tests/test_approval_gate.py` | 7 | `ask_tools` 名单工具走审批、`never` 短路、审计进会话、`agent_id` |
| multi-agent | `tests/test_multi_agent.py` | 4 | A 无 bash / B 有 bash、scoped 系统提示、`meta.cwd`、dispose |

### 5.3 端到端手工测试步骤（需要 API key）

先 `uv run python -m pyagent.cli --web --port 8000` 并打开 `http://127.0.0.1:8000`：

1. **对话闭环**：输入「你好」→ 看到用户消息、助手逐字流式回答。
2. **工具调用**：输入「用 read_file 读 pyproject.toml 的前几行」→ 出现工具卡片（名称 + 参数），结果合并到同一卡片。
3. **审批**：让模型执行需要审批的命令（例如 `bash` 删文件之类）→ 弹出审批弹窗 → 选「允许一次」后执行；「拒绝」则工具返回被拒。
4. **刷新恢复**：刷新页面 → 对话从 `/api/session` 重建（不丢历史）。
5. **重连补全**：浏览器 DevTools 里断开 SSE / 断网再恢复 → 重连带 `since=<lastSeq>`，事件不丢不重复。
6. **取消**：回答过程中点「取消」→ `POST /api/cancel`，`turn/end` reason 为 `aborted`。

### 5.4 API 端点

| 方法 | 路径 | 用途 |
|---|---|---|
| `POST` | `/api/prompt` | 发消息（body `{text, agent?}`，立即 202，回答走 SSE） |
| `GET` | `/api/events?since=<seq>` | SSE：先补 `since` 之后的历史事件，再推增量（15s 心跳） |
| `GET` | `/api/session?agent=` | 目标会话全量事件（刷新/重连恢复） |
| `GET` | `/api/agents` | 列出已注册 agent id（`[{"id":"A"},{"id":"B"}]`） |
| `GET` | `/api/trace?agent=` | 目标 agent 的上下文快照（derive_messages） |
| `POST` | `/api/approval/{id}` | 回答审批 `{"outcome":"allowed-once"\|"rejected"}` |
| `POST` | `/api/cancel` | 取消目标 agent 轮次（body `{agent?}`） |

> 多智能体：SSE 全局总线里 `session` 事件带 `session_id`、`assistant-chunk` / `approval` 带 `agent_id`；
> 前端按当前选中的 agent 过滤。

### 5.5 计划模式（`/plan`）怎么用

在 Web 界面输入 `/plan <任务>`（或先输入 `/plan` 再发任务）：

1. Agent 进入**计划模式**（header 出现「计划模式」徽章），只读探索，系统提示 `plan_policy` 要求它先出方案；
2. Agent 完成方案后调用 `exit_plan_mode(plan="# 标题\n## Changes\n...\n## Verification\n...\n## Risks\n...")`；
3. 浏览器弹出**方案评审面板**：点「批准并开始执行」→ 退出计划模式并开始实施；点「继续修改」→ 方案被拒，Agent 继续修订并再次提交；
4. 计划模式期间写/执行类工具（`write_file`、`bash` 等）被 `tools/pre-execute` 闸门直接拒绝；`/plan off` 可随时退出。

对应规格：[specs/13-plan.md](./specs/13-plan.md)；测试：`tests/test_plan.py`。

### 5.6 技能（skill）怎么用

**放一个 skill**（项目级，目录或单文件都行）：

```
<project>/.dsh/skills/code-review/SKILL.md     # 目录形态
<project>/.dsh/skills/quick-note.md            # 单文件形态
```

```markdown
---
name: code-review
description: 审查代码的流程
when-to-use: 用户要求评审代码或 PR 时
---
按下面的步骤审查……
```

**自动创建**：对话里让模型「把刚才的流程存成技能」，模型调用 `create_skill` 工具写到
`<project>/.dsh/skills/<name>/SKILL.md`（已存在/非法名/只读沙箱会被拒）。

**加载使用**：启动对话后，目录（`<available_skills>`）会自动注入；模型命中时会调
`skill({name})` 读取全文。**脚本型 skill**：把脚本放 `scripts/`，正文里写怎么调用，
模型用 `bash` 工具（沙箱内）执行——脚本是资源，不是注册的工具。

### 5.6 真实 API 冒烟（需要 `DEEPSEEK_API_KEY`）

```bash
# 简单文本
uv run python -m pyagent.cli --task "回复一个字：好"

# 工具调用
uv run python -m pyagent.cli --task "用 read_file 读 pyproject.toml，告诉我项目名"

# 换模型
uv run python -m pyagent.cli --model deepseek-v4-pro --task "1+1 等于几"
```

---

## 6. 运行轨迹与调试

### 6.1 三种看轨迹的方式

| 方式 | 位置 | 看什么 |
|---|---|---|
| **Web 轨迹面板**（右侧，可折叠） | `http://127.0.0.1:9909/` 右上角「轨迹」按钮 | 每条会话事件（`turn/start`…`turn/end`）、当前上下文、展开 JSON |
| **后端日志** | 终端 + `pyagent/pyagent.log`（已在 `.gitignore`） | 各模块 `logger.info/warning` |
| **事件全量** | `curl http://127.0.0.1:9909/api/session` | 原始事件 JSON 数组 |
| **上下文快照** | `curl http://127.0.0.1:9909/api/trace` | 模型当前会收到的 `derive_messages()` |

**Web 轨迹面板**（右侧，默认展开，点右上角「轨迹」折叠）：

- **事件** tab：按 `seq` 列出全部会话事件；每行 `#seq  type  summary`，点击展开完整 JSON；
  顶部可按类型下拉 + 文本过滤。类型配色：`user/message`、`assistant/message`、`tool/call|result`、`turn/end`。
- **上下文** tab：点「刷新上下文」→ `GET /api/trace` → 列出模型当前会收到的每条 message（role + 内容）。
- **日志** tab：提示日志文件位置（`pyagent/pyagent.log`）。

### 6.2 一次对话的代码执行路径

**调用链（文件:方法）**

```
POST /api/prompt                                  server/app.py:post_prompt
  └─ agent.followup() → Inbox.next_turn 入队 → wake() → _start_driver()
       └─ asyncio.create_task(kick())             agent/loop.py:163/179
            └─ while await self.turn(): pass      agent/loop.py:179  ←「一轮一轮」的循环
                 └─ turn()                        agent/loop.py:213
                    ├─ session.append("turn/start")
                    └─ while True:                agent/loop.py:235  ←「一步一步」的循环
                         ├─ pre_step(target, turn, step)   agent/loop.py:316
                         │    ├─ inbox.claim(target)        agent/inbox.py
                         │    ├─ agent/pre-step waterfall    ② skill/plugin.py:on_pre_step
                         │    │      → ② snapshot 现扫 .dsh/skills（① FilesystemSkillProvider）→ 注入 <available_skills>
                         │    └─ EnterDecision(messages=…)
                         ├─ session.append("step/start", turn, step)
                         ├─ step(decision, turn, step)     agent/loop.py:343
                         │    ├─ _reconcile_system()       agent/loop.py:583 → prompt/service.py:240
                         │    ├─ session.append("user/message")    （仅首次）
                         │    ├─ llm.prepare_call() → DeepSeekAdapter.stream()   llm/service.py → llm/deepseek.py
                         │    ├─ BlockAssembler.accept(chunk)      llm/assembler.py
                         │    ├─ session.append("assistant/message")
                         │    └─ 有 tool-call → _run_tool_calls()  agent/loop.py:471
                         │         ├─ run_calls()                 tools/schedule.py:52（并发 + 按序提交）
                         │         └─ ToolsService.execute → Pipeline.execute()  tools/pipeline.py:131
                         │              ├─ _pre_execute()  → approval/plugin.py gate → Ask
                         │              ├─ _ask_approval() → ApprovalService.request()
                         │              │     → WebRuntime.ask_browser() → SSE approval → 浏览器 → POST /api/approval/{id}
                         │              ├─ 守卫 → 工具体
                         │              │     ├─ write_file → fs/service.py:write
                         │              │     ├─ bash → sandbox/service.py:confine
                         │              │     ├─ ③ skill 工具 → skill/tool.py:_skill_exec → 加载正文
                         │              │     └─ ④ create_skill 工具 → skill/tool.py:_create_skill_exec → 写 SKILL.md
                         │              └─ ToolOutcome → run_calls 写 tool/result
                         ├─ session.append("step/end")
                         └─ 决策：step_end 为 None（还欠工作）或 inbox.next_step 有值 → 继续下一 step
                    └─ finally: session.append("turn/end")
```

**时序图（mermaid）**

```mermaid
sequenceDiagram
  participant U as 浏览器(你)
  participant S as server/app.py
  participant L as agent/loop.py TurnLoop
  participant Sig as session/log.py
  participant Sk as skill/plugin.py
  participant LLM as llm/DeepSeekAdapter
  participant T as tools/pipeline.py
  participant A as approval + WebRuntime

  U->>S: POST /api/prompt {text, agent}
  S->>L: agent.followup(msg) → inbox.next_turn → kick()
  loop while turn() 返回 True（还有输入）
    L->>Sig: append turn/start
    loop while 还有 step（step() 返回 None 或 inbox 有 next-step）
      L->>Sk: pre_step() → agent/pre-step waterfall
      Sk-->>L: ② 注入 <available_skills>（① snapshot 现扫 .dsh/skills；首次/变更时）
      L->>Sig: append step/start
      L->>Sig: append user/message
      L->>LLM: prepare_call → stream(messages=derive_messages())
      LLM-->>L: text / tool-call chunks → BlockAssembler
      L->>Sig: append assistant/message
      alt 有 tool-call
        L->>T: _run_tool_calls → run_calls → ToolService.execute
        T->>A: Ask（ask_tools 名单内）→ SSE approval → 弹窗
        A-->>T: allowed-once / rejected
        opt 工具是 skill / create_skill
          T->>Sk: ③ _skill_exec → skills.get() 读正文 → <skill_content>
          T->>Sk: ④ _create_skill_exec → 写 .dsh/skills/<name>/SKILL.md
        end
        T->>Sig: tool/result
        L-->>L: step() 返回 None → 继续下一步
      else 只有文本
        L-->>L: step() 返回 Completed → 本轮结束
      end
      L->>Sig: append step/end
    end
    L->>Sig: append turn/end
  end
```

**步数是怎么判定的？（最常被问的）**

- `turn()` 里是 `while True`：**每一步都 `await self.step(...)`**；
- `step()` 的返回值决定是否继续：
  - 模型回复里 **有 tool-call** → `_run_tool_calls()` 执行工具 → `step()` 返回 **`None`**
    → turn 循环认为「还欠一次模型对工具结果的回应」→ **继续下一步**；
  - 模型回复里 **没有 tool-call**（纯文本）→ `step()` 返回 **`Completed()`** →
    turn 循环 `if turn_ends is not None and not inbox.next_step: break` → **本 turn 结束**；
  - 被 `max-tokens` 截断 → `MaxTokens()`；取消 → `Aborted`；异常 → `Errored()`。
- 所以 **步数不是预先算的**：模型「先调工具 → 看结果 → 再调工具 → …… → 最后给答复」
  的来回次数 = 步数。例：你的第 3 轮里有 5 次 `write_file/read_file/glob` 这类
  tool-call → 6 个 step（最后一个 step 是纯文本答复）。

> 在轨迹面板里按顺序看 `turn/start` → `step/start` → `assistant/message` → `tool/call` →
> `tool/result` → `step/end` → `turn/end`，就是上表这条路径的事件投影。

#### skill（技能）的 4 个接入点

skill 不是一条直线，它挂在主流程的**四个点**上——对照轨迹面板就能认出来：

| # | 接入点 | 代码 | 触发 | 在轨迹/日志里长什么样 |
|---|---|---|---|---|
| ① | **发现** | `skill/filesystem.py:FilesystemSkillProvider.list` + `skill/registry.py:SkillsService.list` | 每次 `snapshot()` 现扫（不缓存） | 无事件（纯读盘） |
| ② | **目录注入** | `skill/plugin.py:on_pre_step` ← `agent/loop.py:pre_step` 的 `agent/pre-step` waterfall | 每个 step 的 pre-step；文本与历史目录消息相同则**不重复注入** | `user/message`（`source=injected`）里带 `<system-reminder>` + `<available_skills>` |
| ③ | **加载正文** | `skill/tool.py:_skill_exec`（`skill` 工具） | 模型调 `skill({name})`；不在 `ask_tools` → **不弹审批** | `tool/call skill` → `tool/result <skill_content …>` |
| ④ | **自动创建** | `skill/tool.py:_create_skill_exec`（`create_skill` 工具） | 模型调 `create_skill({name, description, content})` | `tool/call create_skill` → `tool/result`（写 `<project>/.dsh/skills/<name>/SKILL.md`） |

**按日志走一遍**（`add-numbers-plus-100` 这个技能）：

```
第1轮 pre_step ── ① snapshot 扫 <project>/.dsh/skills/add-numbers-plus-100/SKILL.md
                ── ② 与历史比较：从没注入过 → 往 decision.messages 追加 <available_skills> 目录
                     → 轨迹 #5 user/message <system-reminder>…A skill is a reusable…
第2/3轮 pre_step ── ② 文本没变 → 不注入（日志里没有第二条 <available_skills>）
第3轮 step1 ── 模型看到目录，输出 tool-call skill({"name":"add-numbers-plus-100"})   #26
             ── ③ _skill_exec → skills.get(name)（每次重新读文件，不缓存）
                → render_skill_content() → <skill_content>…</skill_content>          #27
             ── 模型按正文指令继续（接着 write_file 写结果）                          #31…
```

**要点**
- 目录（`<available_skills>`）**只含 name + description**，不含正文/路径；正文要等模型显式调 `skill()` 才加载（省 token）
- `disable-model-invocation: true` 的技能**不出现**在目录里、`skill()` 也拒绝它
- `create_skill` 写完文件后**下一次** `pre_step` 的 `snapshot()` 就会扫到它 → 目录文本变了 → 自动注入一条新的 `<available_skills>`（**不需要重启**）
- 技能里的**脚本**（`<skill>/scripts/*.py`）只是普通文件：`<skill_resources>` 里给出 `Base directory` 和 `Scripts directory` 提示，模型用 `bash` 工具执行（走沙箱）；`skill` 工具本身不执行脚本

### 6.3 打断点（逐行看执行）

**方式 A：`breakpoint()`（最快，适合同步/单步）**

在任意源码行前加 `breakpoint()`（Python 3.7+ 内置，进 `pdb`）：

```python
# 例：agent/loop.py 的 step() 开头
breakpoint()
```

```bash
uv run python -m pyagent.cli --web --port 9909
```

触发到该行时终端进入 `(Pdb)`：

| 命令 | 作用 |
|---|---|
| `n` / `s` | 下一步 / 进入函数 |
| `p 变量` / `pp 表达式` | 打印变量 |
| `l` / `w` | 看代码 / 看调用栈 |
| `c` | 继续到下一个断点 |
| `q` | 退出 |

> ⚠ Windows + uvicorn + asyncio 下，pdb 在事件循环里会**阻塞整个循环**（其它请求/SSE 停住）。
> 调试同步路径（如单步走完一次 tool 调用）可以；调试完整异步流程建议用方式 B。

**方式 B：`debugpy` + VS Code（推荐，异步友好）**

`debugpy` 已加 dev 依赖（`pyproject.toml` 的 dev group）。两种用法：

**B1. 一条命令：`--debug` + attach（web 模式）**

```bash
uv run python -m pyagent.cli --web --debug --port 9909
# → [pyagent] debugpy listening on 127.0.0.1:5678 — attach with VS Code 'pyagent: attach (web)'
# 进程停在 wait_for_client()，此时在 VS Code 里 F5 选 "pyagent: attach (web)"
```

`--debug` 会在 `main()` 里先 `debugpy.listen(("127.0.0.1", 5678))` 再 `wait_for_client()`。
可用环境变量：`PYAGENT_DEBUG_PORT`（默认 5678）、`PYAGENT_DEBUG_WAIT=0`（不等客户端）。

**B2. 直接 F5：`pyagent: launch (web)`**

`.vscode/launch.json`（工作区根，`newagent/` 下）已含：

```json
{
  "name": "pyagent: launch (web)",
  "type": "debugpy",
  "request": "launch",
  "module": "pyagent.cli",
  "args": ["--web", "--debug", "--port", "9909"],
  "cwd": "${workspaceFolder}/pyagent",
  "console": "integratedTerminal",
  "justMyCode": false
}
```

> ⚠ 两个易错点：
> 1. **attach 必须有一个已经在 listen 5678 的进程**（用 `--debug` 启动的那个）；`attach` 自己**不会**启动 pyagent。
> 2. launch 配置的 `cwd` 必须是 `pyagent/`（`${workspaceFolder}/pyagent`），否则 `python -m pyagent.cli` 找不到模块。

3. 在 VS Code 里点行号左侧设断点（如 `agent/loop.py:step`、`llm/service.py:stream`、
   `tools/pipeline.py:execute`、`sandbox/service.py:confine`）→ F5 启动/附加 → 命中断点时
   可以看变量、调用栈、逐行执行。

**方式 C：命令行 pdb**

```bash
uv run python -m pdb -m pyagent.cli --task "用 read_file 读 pyproject.toml"
# (Pdb) b pyagent.agent.loop:TurnLoop.step
# (Pdb) c
```

### 6.4 日志

运行 `python -m pyagent.cli` 会自动 `logging.basicConfig`：

- 控制台输出 + **`pyagent/pyagent.log`**（当前工作目录，已 gitignore）
- 级别 `PYAGENT_LOG_LEVEL=DEBUG` 可调（默认 INFO）
- 看日志：`tail -f pyagent/pyagent.log`

### 6.5 常见问题

- **断点打不中**：确认 `justMyCode: false`；确认进程真的走到该行（比如 `sandbox.confine` 只在 `bash` 工具执行时才会被调）。用轨迹面板先看事件顺序，再决定断在哪。
- **Web 面板没看到轨迹**：刷新页面；`/api/session` 有数据（`curl http://127.0.0.1:9909/api/session`）；或看 `/api/trace` 是否 200。
- **流式没有逐字出来**：确认后端已转发 `agent/assistant-stream` → `assistant-chunk`（本版已修）；刷新页面重连 SSE。

---

## 7. 注意事项 / 常见问题

- **Windows 沙箱（M9.5 已实现）**：用 Win32 受限令牌（`CreateRestrictedToken` WRITE_RESTRICTED + capability SID + Low integrity），`enforcement=partial`（只限制写入/删除，读不受限）。`read-only` 写全拒；`workspace-write` 只允许写工作区 + 私有 temp。测试见 `tests/test_sandbox_win.py`。若探针失败仍走 fail-closed（`SandboxUnavailableError`）。
- **Windows 上如果报 `SandboxUnavailableError`**：检查是否被安全软件拦截了 `CreateRestrictedToken` / `SetNamedSecurityInfoW`；normal 用户态即可用（不要求管理员）。
- **key 不生效**：确认 `pyagent/.env` 存在且有 `DEEPSEEK_API_KEY=sk-...`（或设了环境变量）；不要提交 `.env`。
- **`uv run` 找不到模块**：在 `pyagent/` 目录执行（`uv sync` 已安装本包）。
- **前端页面 404 / 无 UI**：先 `cd web && npm run build` 生成 `web/dist/`。
- **端口被占用**：`--port 8001` 换端口。
- **审批超时**：服务端 5 分钟超时 → `unavailable` → 视为拒绝（不会自动放行）。

---

## 8. 参考

- 设计规格：`specs/00-overview.md`（总纲）~ `specs/11-web.md`
- 开发规范：`CLAUDE.md`
- 对比参考（dsh 原文分析）：`../dsh-architecture-design.md`、`../dsh-five-mechanisms.md`
