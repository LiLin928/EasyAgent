# pyagent 项目指令 (CLAUDE.md)

> 本文件是 pyagent 项目的 Claude Code 指令。所有 agent 在本仓库工作前**必须**阅读并遵循。

---

## 1. 项目概述

`pyagent` 是一个**从零自研的 Python AI 智能体（agent harness）**，用于**学习与研究** DeepSeek Harness（dsh）的核心设计。它不是 dsh 的 Python 客户端，也不是对 dsh 的移植——而是**参照 dsh 设计、用 Python 重新实现一遍**，从而理解「一切皆插件 + 事件溯源」在另一种语言里怎么落地。

- **后端**：Python 3.11 + pydantic + httpx + FastAPI/uvicorn（`pyagent/`，未开始实现）
- **前端**：Vue 3 + TypeScript + Vite（`web/`，**本次决定：前端用 Vue**）
- **状态**：**设计已定稿评审通过；开发未启动**

> 定位是「学习/研究原型」：完整实现机制、不砍功能，但允许明确声明的简化（每个模块都有「刻意简化声明」章节）。

---

## 2. 技术栈

| 层 | 选型 |
|---|---|
| 包管理 | **uv**（`uv venv --python 3.11`、`uv sync`、`uv run ...`、`uv.lock`） |
| 语言 | Python 3.11+ |
| 校验 | pydantic 2.x（承担 dsh schemastery / standard-schema 的角色） |
| HTTP | httpx（异步） |
| Web 服务 | FastAPI + uvicorn（SSE 用 `StreamingResponse`） |
| CLI | typer |
| 终端输出 | rich |
| 测试 | pytest + pytest-asyncio |
| 前端 | **Vue 3 + TypeScript + Vite**（Vue 是本次新增决定） |

**后端依赖**：`pydantic / httpx / fastapi / uvicorn / rich / typer` + dev `pytest / pytest-asyncio`（实际以 `pyproject.toml` 为准）。

---

## 3. 开发环境

- **本机**：Windows。Python 用 **uv** 管理：`uv venv --python 3.11`、`uv run ...`。
- 本机系统 Python 为 3.10.11，**与项目不一致**；**禁止直接调用系统 `python` / `pip`**，所有命令走 `uv run`。
- 虚拟环境：`pyagent/.venv`（已创建，CPython 3.11.15）
- 工作目录：`D:\4-MyProject\deepseek-harness\newagent\pyagent\`
- 当前 `pyagent/` 下只有 `specs/`（设计文档）、`pyproject.toml`、`uv.lock`、`.gitignore`；`src/`、`tests/`、`web/` 尚未建立。

---

## 4. 常用命令（在 `pyagent/` 下执行）

```bash
# 环境
uv venv --python 3.11          # 首次创建（已建好）
uv sync                        # 同步依赖到 .venv
uv add <pkg>                   # 加依赖（写 pyproject 并更新 uv.lock）

# 测试
uv run pytest                  # 全量
uv run pytest tests/test_xxx.py -v
uv run pytest -q               # 安静模式

# 运行
uv run python -m pyagent.cli   # CLI 入口
uv run uvicorn ...             # Web 服务（FastAPI）

# 前端（web/ 下，尚未初始化）
npm run dev
npm run build
```

**原则：所有 Python 命令都经 `uv run` 执行**，保证版本与依赖一致。

---

## 5. ⚡ 命令授权

**用户已授权：本项目中所有 `uv` / `pytest` / `git` / `npm` / `curl` / `powershell` 等命令，agent 可直接运行，无需逐条询问权限。**

**唯一例外：删除文件或破坏性操作（`rm` / `git rm` / `git reset --hard` / 覆盖未备份文件等）必须先询问用户确认。**

---

## 6. 开发约定

### 6.1 架构原则（来自设计规格，**勿偏离**）

- **方案 A：事件溯源为主轴** —— 会话日志是唯一真源；模型历史每步都从日志 `derive_messages()` 推导。
- **模型可见 ⟺ 已记录**：任何发给模型的内容都必须能从日志重建。
- **一切皆插件（完整 Cordis 语义）**：Context / Service / Fiber / effect / 五种事件派发全部自写。
- **契约与实现分离**：`agent` 只声明 `Agent` 协议（`types.py`）；`agent-loop` 的 `TurnLoop` 是唯一实现。**插件只依赖 `types.py`，绝不依赖 `loop.py`。**
- **依赖只能向下**：`kernel` 不能 import 任何业务模块；业务模块之间不能直接 import，只能通过 `ctx.<service>`。
- **空根 + 有序 patch**：profile 根配置永远是空数组；所有插件都是被 patch 插入的。
- **fail-closed**：审批只放行 `allowed-once`；沙箱无后端直接 `SandboxUnavailableError`，绝不放行。
- **一次同意 ≠ 永久提权**：提权只对当次调用生效。
- **Python 特有约定**：类型标注必写；用 `dataclass` / `Protocol` / `Literal` / `NewType` 表达契约；`ctx.<service>` 用 `__getattr__` + `__getitem__` 双通道并配 `.pyi` 存根。

> ⚠️ 所有「刻意简化」只能在 _已声明_ 的范围内做（见各模块设计的「刻意简化声明」章节）。任何偏离设计规格的实现都先改规格、再改代码。

### 6.2 代码规范

- **异步优先**：`async def` + `asyncio`；文件 I/O 用 `asyncio.to_thread` 避免阻塞事件循环。
- **TDD**：先写失败测试 → 实现 → 测试通过 → commit。
- **每条设计都要有验收标准**：每个模块规格的「验收标准」章节是硬约束；实现时逐条对照测试。
- 每个模块文档都在 `pyagent/specs/`，编码前先读对应那份。

### 6.3 提交

- Conventional Commits：`feat:` / `fix:` / `chore:` / `test:` / `docs:`。
- 每个里程碑（M1→M9）末尾提交一次。

---

## 7. 目录结构（规划）

```
pyagent/
├── CLAUDE.md              # 本文件
├── pyproject.toml         # uv 项目配置
├── uv.lock                # 锁文件
├── specs/                 # 设计规格（12 份：总纲 + 11 模块）
│   ├── 00-overview.md
│   ├── 01-kernel.md … 11-web.md
├── src/pyagent/           # （未建）后端源码
│   ├── kernel/            # Context / Service / Fiber / effect / 事件
│   ├── config/            # cordis.yaml + patch 层叠
│   ├── session/           # 事件日志 + Surface + 持久化
│   ├── llm/               # StreamChunk + 适配器
│   ├── prompt/            # 系统提示组装
│   ├── tools/             # 注册表 + 八段流水线
│   ├── agent/             # Agent 协议 + TurnLoop
│   ├── sandbox/           # 改写 argv
│   ├── approval/          # 封闭四值 + allowed-once
│   ├── fs/                # 先读后改 + CAS
│   ├── plan/              # 计划模式：/plan + exit_plan_mode + 方案评审闸门
│   ├── subagent/          # 子代理：spawn/fork 委派 + 控制工具 + 血缘 + 摘要回传
│   ├── projects.py        # 多项目：p1/p2 自增 + 懒加载 A/B + 并行 + 恢复
│   ├── server/            # FastAPI + SSE
│   ├── subprocess/        # 唯一进程入口
│   └── shell/             # 命令语义（resolve → Spec）
├── tests/                 # （未建）pytest
└── web/                   # （未建）Vue 3 + TS 前端
```

---

## 8. 关联文档（工作前必读相关部分）

- **设计总纲**：`specs/00-overview.md`（含 Python 与 TypeScript 的差异处理、11 模块地图、M1–M9 里程碑）
- **模块详设**：`specs/01-kernel.md` ~ `specs/11-web.md`；`specs/13-plan.md`（计划模式）；`specs/14-subagent.md`（子代理）
- **对比参考（dsh 原文分析）**：
  - `../dsh-architecture-design.md`（总体架构与方案设计）
  - `../dsh-five-mechanisms.md`（智能体/记忆/任务/工具/沙箱 运行详解）

---

## 9. 当前进度

- ✅ 设计规格 12 份完成并评审通过（`specs/`）
- ✅ uv 工具链就绪（Python 3.11.15、依赖已装、`uv.lock` 已生成）
- ✅ 前端选型确定：**Vue**（尚未建 `web/`）
- ⏳ **开发未启动**（等用户明确指令）

### 里程碑（按依赖顺序）

| 里程碑 | 内容 |
|---|---|
| M1 | kernel（Context/Service/Fiber/effect/事件） |
| M2 | config（cordis.yaml + patch 层叠） |
| M3 | session（日志 + `derive_messages`） |
| M4 | llm（适配器 + 流式 chunk） |
| M5 | tools（注册表 + 流水线） |
| M6 | agent（TurnLoop） |
| M7 | sandbox + approval + fs |
| M8 | prompt（系统提示组装） |
| M9 | server + web（Vue 前端） |

---

## 10. 重要决策（勿随意更改）

- **纯自研内核**，不依赖 dsh 运行时；结构严格对照 dsh，便于边写边读源码。
- **架构路线：事件溯源为主轴**（方案 A）。
- **完整 Cordis 语义**：五种事件派发、Fiber 六态、可逆副作用。
- **语言 Python 3.11+，由 uv 管理**。
- **前端用 Vue**（本次新增决定；替代设计规格中原先写的 React + Vite 8）。
- **刻意简化已声明**：只做 DeepSeek 一个 provider（OpenAI 兼容端点）、只做 Linux bwrap 沙箱、单机回环认证、单一 v1 会话格式、不做 Typert / 客户端插件图。

---

## 11. 前端约定（Vue）

- **技术栈**：Vue 3（`<script setup lang="ts">`）+ TypeScript + Vite。
- **状态**：Pinia（如需）；路由 Vue Router。
- **与后端交互**：仅通过 HTTP/SSE 访问后端（`POST /api/prompt`、`GET /api/events` SSE、`GET /api/session`、`POST /api/approval/{id}`、`POST /api/cancel`）。
- **核心约定（来自设计）**：**前端接收的是原始会话事件流，自己折叠成对话视图**——不做「后端算好 UI 状态」。折叠函数必须是**纯函数**（纯 reducer），以便重放与重连。
- **流式**：SSE 增量更新；断线重连带 `since=<lastSeq>` 补齐。
- **不做**：客户端插件图、Slots / keyed renderer、多会话管理（按设计已声明简化）。

---

## 12. 备注

- 规则来源：设计规格（`specs/`）+ 用户逐轮确认的决定（uv、Vue）。
- 若与「设计规格」冲突，**以本文件为准并同步更新规格**。
