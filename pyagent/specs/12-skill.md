# 模块 12：技能（skill）

- 目录：`pyagent/skill/`
- 服务：`ctx.skills`
- dsh 对应：`packages/skill/skill/`（注册表）、`packages/skill/skill-filesystem/`（本地发现）、`packages/skill/tool-skill/`（会话目录 + `skill` 工具）
- 参考：EasyRag `backend/app/core/agent/skill_tool_executor.py`（可执行脚本型技能，本模块**不取**其做法，见 §12）

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 从项目目录发现 skill（`SKILL.md` + frontmatter） | skill 正文怎么写（用户/模型的内容） |
| 合并多来源候选、按名字去重（rank / 作用域） | 工具怎么执行（tools 管） |
| 会话目录注入（`<available_skills>`） | 系统提示拼装（prompt 管） |
| `skill` 工具（按需加载正文） | 模型决定要不要加载（模型自己决定） |
| `create_skill` 工具（把新 skill 写进项目目录） | 文件权限/沙箱（fs + sandbox 管） |

一句话：**让模型"知道有哪些技能、按需读取技能全文、也能把新学到的流程写回项目"。**

---

## 2. 核心概念：skill 是"指令"，不是"工具"

- skill = **一份 `SKILL.md`**（frontmatter 元数据 + Markdown 正文），告诉模型"这件事按什么流程做"。
- **不是** 一个可调用工具：模型先看到目录（name + description），需要时调 `skill({name})` 读取全文，然后**按正文的指令行事**（正文里面可以教它调用已有工具 / 执行脚本）。
- 会话目录是**注入到对话里的 `user` 消息**（`source="injected"`），不是系统提示：因为它是"本轮可用的技能清单"这类会变化的信息，放在 system（节点 0）会破坏缓存前缀。

### 2.1 可执行脚本型 skill 怎么设计？（重要）

**采用 dsh 的模型：脚本是技能目录里的"资源"，执行走通用 `bash` 工具（已进沙箱）。**

```
.dsh/skills/video-encode/
├── SKILL.md              # 指令：用 python3 scripts/encode.py <输入> <输出>
└── scripts/
    └── encode.py         # 普通文件，不是注册的"工具"
```

- `skill()` 加载时返回 `<skill_content>`，其中 `<skill_resources>` 给出 **base directory**（该 skill 目录）并提示「相对路径按本目录解析」
- 模型读完正文后，自己用 `bash` 工具执行 `python3 scripts/encode.py ...` —— 命令经过 `ctx.sandbox`（`workspace-write` / `read-only`），**与其它命令同一种限制**
- **不做**：`scripts[]` 内联代码、把 skill 自动注册为工具、专门的 `run_script` 工具或二次沙箱（那是 EasyRag 的做法：skill → LangChain StructuredTool → OpenSandbox 容器，重且与我们的进程内沙箱重复）

**对照 EasyRag**（`backend/app/core/agent/skill_tool_executor.py`）：
| | EasyRag | 本模块 |
|---|---|---|
| 脚本形态 | `Skill.scripts = [{name, content}]`（内联 Python 字符串，存数据库） | 技能目录下的真实文件（`scripts/*.py`） |
| 暴露方式 | 每个带脚本的技能变成 LangChain `StructuredTool`（名字 `skill_<name>`，参数 `query`） | 不注册为工具；模型用 `bash` 调用 |
| 执行环境 | OpenSandbox 容器（`python:3.10-alpine`，30s，256MB） | `ctx.sandbox`（同所有命令） |
| 入口包装 | 自动包 `inputs` + 找 `main/run/execute` | 不需要——脚本就是普通脚本，怎么跑写在 `SKILL.md` 里 |

> 如果以后想要"脚本技能自动变成工具"，可以作为叠加：`SKILL.md` 声明脚本 → 动态注册工具。**本期不做**。

---

## 3. 数据结构（`types.py`）

```python
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")   # kebab-case

@dataclass(frozen=True)
class SkillInvocation:
    model_invocable: bool = True      # disable-model-invocation: true → False
    user_invocable: bool = True       # user-invocable: false → False

@dataclass(frozen=True)
class SkillSummary:
    name: str
    description: str
    when_to_use: str | None = None
    invocation: SkillInvocation = SkillInvocation()
    source: str = "project-dsh"       # project-dsh | user-dsh | runtime
    provider: str = "filesystem"
    rank: int = 100                   # 越小越优先
    path: str | None = None           # SKILL.md 的绝对路径（元数据，模型目录里不再下发）
    directory: str | None = None      # skill 目录（resourceBase，directory 形态）
    scripts_dir: str | None = None    # <directory>/scripts 存在时为该路径（方便模型找脚本）

@dataclass(frozen=True)
class SkillDefinition(SkillSummary):
    content: str = ""                 # Markdown 正文（去掉 frontmatter）

@dataclass(frozen=True)
class SkillCandidate:
    summary: SkillSummary
    locator: dict                     # 不透明句柄（{"path": ..., "dir": ...}）
```

`SkillProvider` 协议：
```python
async def list(self, options: SkillLookupOptions) -> list[SkillCandidate]
async def get(self, candidate: SkillCandidate, options: SkillLookupOptions) -> SkillDefinition | None
```
`SkillLookupOptions`：`cwd: str | None`、`signal: Any = None`。

---

## 4. 服务：`ctx.skills`（`registry.py`）

```python
class SkillsService:
    def register_provider(self, name: str, provider: SkillProvider) -> Callable[[], None]
    def register(self, skill: SkillDefinition, *, scope=None) -> Callable[[], None]  # 运行时注册
    async def list(self, *, cwd=None, scope=None) -> list[SkillSummary]              # 按 name 排序
    async def get(self, name, *, cwd=None, scope=None) -> SkillDefinition | None
    async def snapshot(self, *, cwd=None, scope=None) -> SkillSnapshot               # (skills, complete)
```

**合并规则**（同一层内）：
1. `rank` 小的赢；
2. 同 rank → provider 注册先的赢；
3. 同 provider → 先出现的赢。

**作用域**：scoped（agent scope）里的同名 skill 赢 global（复用 tools 的 scoped 层模式）。

**失败**：某个 provider 的 `list()` 抛错 → 记 warn、跳过、`complete=False`；不打断其它 provider。

**不做缓存**：每次 `list()` 现扫目录（见 §13 刻意简化）。`get()` 每次重新读文件 → 改正文后下一次调用即生效。

`SkillSnapshot`：`skills: list[SkillSummary]`、`complete: bool`。

---

## 5. 本地发现（`filesystem.py`）

- **项目根**：从 `cwd` 向上找包含 `.git` 的祖先目录；找不到用 `cwd` 自身
- **根目录**：`<project_root>/.dsh/skills/`（rank 100，命中 `source="project-dsh"`）
- 可选：`~/.dsh/skills/`（rank 400，`source="user-dsh"`）
- **两种形态**：
  - 目录包：`<root>/<name>/SKILL.md`
  - 单文件：`<root>/<name>.md`
  - **不递归**（`**/SKILL.md` 不支持）
- **frontmatter**（`frontmatter.py`，YAML，复用 `pyyaml`）：
  ```markdown
  ---
  name: code-review
  description: 一句话描述（目录中展示，必填）
  when-to-use: 何时使用（可选）
  disable-model-invocation: false
  user-invocable: true
  ---
  正文…
  ```
  - `name` 缺省 → 目录名 / 文件名；不合法（非 kebab-case）→ **跳过并 warn**
  - `description` 缺失或空 → **跳过并 warn**
  - frontmatter 解析失败 / 文件读取失败 → 跳过并 warn
  - 无 frontmatter → 整篇当正文，name 用目录名、description 缺失 → 跳过
- **list 时只读元数据**（不进正文）；**get 时读正文**；都 `asyncio.to_thread`
- `directory` = `<root>/<name>`；单文件形态 = `<root>`（所在目录）
- `scripts_dir`：`<directory>/scripts` 存在时填入，供 `<skill_resources>` 提示模型

---

## 6. 渲染：`render_skill_content`（`render.py`）

```xml
<skill_content name="video-encode">
<skill_resources>
Base directory for this skill: D:\proj\.dsh\skills\video-encode
Resolve relative paths mentioned by this skill against the base directory before using them. Load referenced resources only as needed.
Scripts directory: D:\proj\.dsh\skills\video-encode\scripts
</skill_resources>

<skill_instructions>
…正文…
</skill_instructions>
</skill_content>
```

- `name` 属性做 XML 转义；正文**原样**嵌入（skill 是本地可信内容）
- `Scripts directory` 行只在 `scripts_dir` 存在时加

---

## 7. 两个工具（`tool.py`）

### 7.1 `skill({name})`

- 参数：`{"name": {"type": "string"}}`（required）
- 校验 kebab-case → `skills.get(name, cwd=..., scope=agent)`
- 找不到 / `not model_invocable` → `is_error=True`，文案 `skill "<name>" is not available`
- 成功 → `render_skill_content(def)`
- `is_concurrency_safe = True`（只读）
- **不做用户 `/name` 触发**（见 §13）

### 7.2 `create_skill({name, description, when_to_use?, content})`

- 参数：`name` / `description` / `content` 必填，`when_to_use` 可选
- 校验：name kebab-case 且不含 `/`、`\`、`..`（防越界）
- 目标：**`<project_root>/.dsh/skills/<name>/SKILL.md`**（项目级；`project_root` 同 §5）
- **已存在 → 拒绝**（不覆盖），返回错误
- 写入由 `ctx.fs` 负责（`CreateIfAbsent` 语义）：
  - `workspace-write` 下 `.dsh` 在 workspace 内 → 允许
  - `read-only` → `FS_SANDBOX_DENIED`（沙箱语义，经 tools 流水线报 `is_error`）
  - 无 `ctx.fs` → 回退 `pathlib`（仅单元测试 / 极简宿主用）
- 内容格式：
  ```markdown
  ---
  name: <name>
  description: <description>
  when-to-use: <when_to_use>     # 给了才写
  ---
  <content>
  ```
- 返回 `{"name": ..., "path": ".dsh/skills/<name>/SKILL.md"}`（相对项目根展示）
- `is_concurrency_safe = False`（写）
- **B 闭环**：写完 → 下一次 `list()`（现扫）就能看到 → 模型可通过 `skill()` 加载

---

## 8. 会话目录注入（`agent/pre-step`）

`SkillPlugin.apply` 里 `ctx.on("agent/pre-step", handler)`：

```
1. cwd = session 的 cwd（没有则 os.getcwd()）；scope = agent
2. snapshot(cwd, scope) → 过滤 model_invocable → 按 name 排序
3. 渲染 <available_skills>（只 name + description；description 截断 500 字符、XML 转义）
4. digest = sha256(渲染文本)
5. 在 session 历史 user/message 里找最近一条带 <available_skills> 的注入消息 → 比 digest
6. 相同 → 不改 decision；不同 → 用新消息替换（没有则追加到 decision.messages 末尾）
7. 空目录且无历史 → 不注入；decision.kind == "reject" → 原样返回
```

消息形态（`UserMessage(source="injected")`）：

```
<system-reminder>
A skill is a reusable set of task-specific instructions. The following skills are available in this session:

<available_skills>
- name: code-review
  description: ...
</available_skills>

If the user names a skill, or the task clearly matches a skill's description, call the `skill` tool with the exact skill name before taking task actions. Load all applicable skills, then follow their full instructions. This catalog contains summaries only; do not infer or follow a skill's instructions until it has been loaded.
</system-reminder>
```

---

## 9. 接线（`plugin.py` + `base.yml`）

```yaml
- id: skill
  name: pyagent.skill.plugin
  config: {}
```

`SkillPlugin.inject = ("tools",)`；`apply(ctx, config)`：
1. `svc = SkillsService(ctx)`；`ctx.provide("skills", svc)`
2. `svc.register_provider("filesystem", FilesystemSkillProvider())`
3. `ctx.tools.register(skill_tool(...))`、`ctx.tools.register(create_skill_tool(...))`
4. `ctx.on("agent/pre-step", _inject_catalog)`

---

## 10. 时序

```mermaid
sequenceDiagram
  participant Agent as TurnLoop
  participant Skill as SkillPlugin
  participant Reg as ctx.skills
  participant FS as .dsh/skills
  participant Tool as ctx.tools

  Agent->>Skill: agent/pre-step
  Skill->>Reg: snapshot(cwd, scope=agent)
  Reg->>FS: 扫目录（SKILL.md）
  FS-->>Reg: candidates
  Reg-->>Skill: [summaries], complete
  Skill-->>Agent: decision.messages + <available_skills>

  Agent->>Tool: 模型调 skill({name})
  Tool->>Reg: get(name)
  Reg->>FS: 重新读正文
  FS-->>Tool: SkillDefinition
  Tool-->>Agent: <skill_content>…</skill_content>

  Agent->>Tool: 模型调 create_skill({name, description, content})
  Tool->>FS: 写 .dsh/skills/<name>/SKILL.md（经 ctx.fs）
  Tool-->>Agent: {path: .dsh/skills/<name>/SKILL.md}
  Note over Reg: 下次 snapshot 现扫即可看到新 skill
```

---

## 11. 错误处理

| 情形 | 行为 |
|---|---|
| 非法 skill 名（非 kebab-case） | 发现时跳过并 warn；`skill()` 返回 not available；`create_skill` 报错 |
| 缺 `description` | 跳过并 warn |
| frontmatter YAML 坏 | 跳过并 warn |
| provider `list()` 抛错 | warn + 跳过 + `complete=False` |
| `skill()` 找不到 | `is_error` 结果，文案 `skill "<name>" is not available` |
| `skill()` 命中 `disable-model-invocation` | 同上（不泄露存在） |
| `create_skill` 重名 | `is_error` 结果：`skill "<name>" already exists` |
| `create_skill` 在 `read-only` 沙箱 | 走 `ctx.fs` 的 `FS_SANDBOX_DENIED`（is_error） |
| `create_skill` 名字越界（`../x`） | 拒绝 |

---

## 12. 与 dsh 的对照

| 本模块 | dsh 源码 |
|---|---|
| `SkillsService` / `ctx.skills` | `packages/skill/skill/src/index.ts` |
| 本地发现 + frontmatter | `packages/skill/skill-filesystem/src/index.ts` |
| 会话目录 + `skill` 工具 | `packages/skill/tool-skill/src/index.ts` |
| `renderSkillContent`（`<skill_content>` / `<skill_resources>` / `<skill_instructions>`） | `packages/skill/skill/src/index.ts` |
| 目录注入（`agent/pre-step`） | `packages/skill/tool-skill/src/index.ts` |
| 脚本型 skill（资源文件 + bash 执行） | `.agents/skills/record-browser-gif/`（`SKILL.md` + `scripts/encode_gif.py`） |
| `create_skill`（自动创建） | **dsh 没有**（本实现的增强）；落点项目级 |

---

## 13. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| 多根发现（`.dsh/skills`、`.agents/skills`、custom、user、bundled + rank 600） | 只做 `<project>/.dsh/skills`（+ 可选 `~/.dsh/skills`） |
| chokidar 监听 + 写后失效 + `skills/change` | **每次现扫**（无缓存）；写后自然可见 |
| `user_invocable` 门面 / `/name` 命令 | 字段保留，但没有 UI/命令入口；只做模型可调用 |
| `resourceBase` 的 url / opaque 形态 | 只做 `directory` 形态（本地文件） |
| skill 目录消息的 `catalog` 源 / digest 源 | 只用内容里的 `<available_skills>` 做比对 |
| skill 引用 skill / 结构化输出段 | 不做 |
| `scripts[]` 内联代码 / 技能=工具 / 独立脚本沙箱 | 不做（脚本是资源，用 bash 工具 + 现有沙箱） |
| `create_skill`（自动创建） | **本实现新增**（dsh 没有） |
| `catalogDescriptionMaxLength` 配置项 | 固定 500 |

---

## 14. 验收标准

1. **发现**：`.dsh/skills/foo/SKILL.md` → `ctx.skills.list()` 含 foo（name/description）
2. **加载**：`skill({name:"foo"})` → 返回含 `<skill_content name="foo">` + 正文 + base directory
3. **目录注入**：首次 pre-step 注入 `<available_skills>`（只 name+description）；集合变化 → 整表替换；不变 → 不重复注入
4. **自动创建**：`create_skill(...)` 写出 `<project>/.dsh/skills/<name>/SKILL.md`；下一次 `list()`/`skill()` 可见（B 闭环）
5. **拒绝**：非法名 / 重名 / `../` 越界 / `read-only` 沙箱 → 均报错
6. **`disable-model-invocation: true`**：不出现在目录、`skill()` 返回 not available
7. **排序与去重**：按 name 排序；同层 rank 小赢
8. **脚本**：技能目录的 `scripts/` 出现在 `<skill_resources>`；模型可用 `bash` 执行（沙箱内）
9. **作用域**：scoped 同名 skill 遮蔽 global
10. **回归**：既有 229 条测试全绿

---

## 15. 里程碑

| 里程碑 | 内容 |
|---|---|
| M10 | skill 模块（本文件）：发现 / 目录注入 / `skill` / `create_skill` |
