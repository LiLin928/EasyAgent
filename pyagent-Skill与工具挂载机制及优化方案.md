# pyagent 的 Skill / 工具挂载机制与上下文优化方案

> 对象：`D:\4-MyProject\deepseek-harness\newagent\pyagent`
> 内容：上半部分讲清「skill 和工具是怎么挂到 agent 上、模型怎么知道能调什么」；下半部分分析 skill 变多后的上下文臃肿问题，并给出分阶段优化方案。
> 所有代码行为均按当前源码核对（`src/pyagent/`）。

---

## 先给结论

- **skill 不是注册进某个 agent 的“对象”**，它是磁盘上的文件（`<项目根>/.dsh/skills/<name>/SKILL.md` 或 `<name>.md`）。
- 真正“挂”在 agent 上的是三样东西：**两个工具**（`skill`、`create_skill`）、**一个 pre-step 监听器**（注入目录）、**一个 `skills` 服务**。
- 模型通过**两条通道**知道能调什么：
  1. 请求体里的 `tools` 列表（function calling schema）—— 工具；
  2. 注入到对话里的 `<available_skills>` 目录消息 —— skill。

---

## 补充：代码里在哪里判断「要不要用工具 / 要不要用 skill」

**一句话先答：代码里没有“要不要用工具 / 要不要用 skill”的判断逻辑——这个决定是模型做的。** 代码只负责三件事：把可选项喂给模型、把模型的选择解析出来、执行并做安全闸门。

### 1. 模型“看到可选项”的地方

**工具**：`agent/loop.py: step()` 组装请求时

```python
tools = self._tool_schemas()          # tools.schemas(self) → visible(scope) − restrict
options = StreamOptions(..., tools=tuple(tools), ...)
```

`DeepSeekAdapter.stream` 把 `tools` 转成 OpenAI 的 `{"type":"function", ...}` 放进请求体。模型收到 schema，自己决定要不要调、调哪个。

**skill**：`skill/plugin.py: on_pre_step` 在每步之前把 `<available_skills>` 目录作为一条注入的 user 消息写进历史；目录里只放 `model_invocable` 的 skill：

```python
skills = [s for s in snap.skills if s.invocation.model_invocable]
new_text = render_catalog_message(skills)
```

（`SKILL.md` frontmatter 里 `disable-model-invocation: true` 的 skill 不会出现在目录里，模型看不到也就不会选。）

### 2. 模型“做出决定”的地方

模型返回的流式响应里，`DeepSeekAdapter._parse_chunk` 把 `delta.tool_calls` 归一成 `ToolCallDelta`，`BlockAssembler` 拼成 `ToolCallBlock`（含 `id`、`name`、`arguments`）。然后 **`agent/loop.py: step()` 收尾处** 才做“有没有调工具”的判断：

```python
blocks, reason = assembler.finish()

# 9. 工具调用
tool_calls = [b for b in blocks if getattr(b, "type", "") == "tool-call"]
if tool_calls:
    await self._run_tool_calls(tool_calls, turn_no, step_no, tool_recovery)
    return None                      # 还欠一步：把 tool/result 喂回模型
return Completed()                   # 模型没调工具 → 本步结束
```

这里只是**读结果**：模型输出里带了 `tool-call` 块就执行，没带就收工。

对 skill 来说，模型“使用 skill”其实也是通过工具调用发生的：它输出一个 `tool_call`，`name == "skill"`，参数 `{"name": "code-review"}`，然后：

1. 走 `tools/pipeline.py` 的八段流水线；
2. `skill/tool.py: _skill_exec` 校验名字合法（`is_skill_name`）、取正文（`skills.get(name, cwd=..., scope=agent)`）、再检查一次 `definition.invocation.model_invocable`，不满足就报错“not available”；
3. `render_skill_content` 包成 `<skill_content>…` 作为 `tool/result` 返回，下一步模型读到正文照着做。

所以“要不要用 skill”的决策链条是：**目录里看到名字 → 模型判断相关 → 发 `skill({name})` 工具调用**，代码只做合法性检查和加载。

### 3. 代码里确实有的“把关点”（不是决定用不用，而是决定能不能 / 放不放行）

| 位置 | 作用 |
|---|---|
| `tools/registry.py: visible(scope)` + `restrict` | 决定**模型能看见哪些工具**（A 的 allow 里没有 `bash`，模型连这个 schema 都收不到，自然选不到） |
| `skill/plugin.py: on_pre_step` 的 `model_invocable` 过滤 | 决定**哪些 skill 出现在目录里** |
| `tools/pipeline.py` 的 `tools/pre-execute` → `approval/plugin.py` 的 `gate` | 模型已经决定用某个工具之后，代码决定**是否要弹窗问人**（`ask_tools` 里的 `bash`、`write_file` 返回 `Ask`） |
| `tools/pipeline.py: _ask_approval` | 审批结果不是 `allowed-once` 一律 deny（fail-closed） |
| `sandbox` / `SandboxFsService` | 放行之后仍限制**写到哪** |
| `tools/builtin.py` 的 `is_concurrency_safe` / `execution_mode` | 只影响**怎么并发执行**，不影响用不用 |
| `agent/loop.py` 的 `agent/request-error` → `RetryAction` | 模型调用失败时决定**是否重试**，也不是选工具 |

### 4. 一句话总结

- **选不选工具、选哪个**：模型（因为请求里给了 `tools` schema）；
- **选不选 skill**：模型（因为历史里注入了 `<available_skills>` 目录，然后它通过 `skill` 工具去加载）；
- **代码管的是**：给模型看什么（`schemas`、目录过滤）、怎么解析它的选择（`BlockAssembler` → `tool_calls`）、选择之后的闸门（审批、沙箱、可见性校验）。

---

## 第一部分：当前代码说明

### 一、启动时 skill 插件做了什么

`skill/plugin.py: SkillPlugin.apply()`，四步：

```python
svc = SkillsService(ctx)
ctx.provide("skills", svc)                                    # ① 服务
svc.register_provider("filesystem", FilesystemSkillProvider()) # ② 磁盘扫描器

tools = ctx.try_resolve("tools")
tools.register(skill_tool)                                    # ③ 工具：skill
tools.register(create_skill_tool)                             #    工具：create_skill

ctx.on("agent/pre-step", on_pre_step)                         # ④ 监听器：注入目录
```

这四样都是 effect，插件卸载时自动撤销。插件声明了 `inject = ("tools",)`，所以它等 `tools` 服务就绪才加载（依赖驱动，与 YAML 条目顺序无关）。

**skill 文件在哪**（`skill/filesystem.py`）：

```
<项目根>/.dsh/skills/<name>/SKILL.md      ← 目录包形态
<项目根>/.dsh/skills/<name>.md            ← 单文件形态
```

- `find_project_root(cwd)`：从 cwd 往上找含 `.git` 的目录，找不到就用 cwd 本身。
- `SKILL.md` 开头是 YAML frontmatter：

```markdown
---
name: code-review
description: 审查代码改动，按清单检查常见问题
when-to-use: 用户要求 review / 检查代码时
---
正文：给模型的完整操作指令……
```

- `FilesystemSkillProvider` 只扫项目级目录（`include_user=False` 时不含用户级 `~/.dsh/skills`）；每次 `snapshot()` 都是**现扫磁盘，不缓存**——放一个新文件夹进去，下一轮对话就能被看到。

### 二、模型怎么知道「有哪些工具可以调」

工具走的是 LLM 的 **function calling** 标准通道，不进系统提示。

`agent/loop.py: step()`：

```python
tools = self._tool_schemas()          # → self._tools().schemas(self)
options = StreamOptions(..., tools=tuple(tools), ...)
```

`_tool_schemas()` 传的 `scope` 就是 agent 自身（`self`）。`tools.schemas(scope)` 内部等价于：

```
registry.visible(scope) = 全局注册的工具
                        + 该 scope 层注册的工具（近的遮蔽远的）
                        - restrict(allow/deny) 过滤掉的
```

当前每个 agent 实际能看到的工具：

| 工具 | 来源 | 说明 |
|---|---|---|
| `read_file` / `write_file` / `bash` / `glob` / `grep` | `tools/plugin.py` 注册的全局 5 个 | 内置 |
| `skill` | skill 插件全局注册 | 按名字加载 skill 正文 |
| `create_skill` | skill 插件全局注册 | 把新 skill 写进 `.dsh/skills/` |
| （方案 1 加的 `restrict`） | 每个 agent 自己的 scope 层 | A 看不到 `bash`，B 看得到 |

`DeepSeekAdapter.to_openai_tools()` 再把它们转成 OpenAI 格式：

```json
{"type": "function", "function": {"name": "skill", "description": "...", "parameters": {...}}}
```

放进 HTTP 请求体的 `tools` 字段。模型“知道有这些工具”就是因为它在请求里收到了这份 schema。模型返回 `tool_calls`，loop 的 `_run_tool_calls` 再按名字执行。

### 三、模型怎么知道「有哪些 skill 可以调」—— 两段式

skill 不是工具（不能像工具那样有固定 JSON schema 的参数），它是一段指令文本。如果全量塞进上下文，每个 skill 正文几千字，很浪费。所以设计成**目录 + 按需加载**两步。

#### 第 1 步：目录注入（`agent/pre-step` 监听）

每次 `turn()` 开新 step 前都会跑 `pre_step`，里面的 waterfall 会经过 `on_pre_step`：

```python
decision = await nxt()                       # 先拿到默认的 EnterDecision(messages=用户消息)

cwd = agent.meta["cwd"] or session.cwd or os.getcwd()
snap = await svc.snapshot(cwd=cwd, scope=agent)        # 现扫 .dsh/skills
skills = [s for s in snap.skills if s.invocation.model_invocable]
new_text = render_catalog_message(skills)              # 只含 name + description

messages = list(decision.messages)
messages.append(_make_catalog_message(new_text))       # 追加一条 UserMessage(source="injected")
return EnterDecision(messages=tuple(messages))
```

这条注入消息长这样（`skill/render.py`）：

```xml
<system-reminder>
<available_skills>
- name: code-review
  description: 审查代码改动，按清单检查常见问题
- name: pdf-export
  description: 把文档导出为 PDF
</available_skills>
</system-reminder>
```

然后 `step()` 里它和用户消息一起被 `append("user/message")` 记进日志——所以**模型在对话历史里能看到这份目录**，知道有这些名字的 skill。

**去重/更新逻辑**（`_session_catalog_text`）：在会话历史里找上一次的目录消息——
- 文本一样 → 什么都不做（不会每轮重复追加）；
- 不一样（新加了/删了 skill）→ 把消息列表里那条旧的**替换**成新的，或补一条；
- 会话里从来没有过 → 追加一条。

#### 第 2 步：按需加载（`skill` 工具）

模型看到目录里有个 `code-review` 匹配当前任务，就调用工具：

```json
{"name": "skill", "arguments": {"name": "code-review"}}
```

`skill/tool.py: _skill_exec`：

```python
skills = run_ctx.ctx.try_resolve("skills")
definition = await skills.get(name, cwd=_current_cwd(run_ctx), scope=run_ctx.agent)
return {"name": definition.name, "text": render_skill_content(definition)}
```

`render_skill_content` 把正文包成 `<skill_content>…<skill_instructions>正文</skill_instructions></skill_content>` 作为 `tool/result` 返回。下一 step 模型拿到这段指令，照着做。

所以整体是：**目录常驻上下文（省 token），正文调工具才加载（按需）**。`create_skill` 则是反过来——模型可以把新技能写成 `SKILL.md` 存进项目，下次 pre-step 扫描时目录里就多了一项。

### 四、和「挂载到智能体」的关系

严格说，skill 本身**不挂 agent**，`SkillsService` 是全局的；但两个环节是按 agent 隔离的：

1. **目录扫描的 cwd**：`on_pre_step` 里优先用 `agent.meta["cwd"]`（已改）——所以 A 的 `.dsh/skills` 和 B 的 `.dsh/skills` 可以各自不同；
2. **工具可见性**：`skill`、`create_skill` 是全局注册的工具，但 `restrict` 会按 scope 过滤——方案 1 里 A/B 的 `allow` 都列了它们才看得见；如果某个 agent 的 allow 不包含 `skill`，它连调用的资格都没有（模型连 schema 都收不到）。

**已知小坑**：`skill/tool.py` 里的 `_current_cwd()` 现在只读 `session.cwd` → 回退 `os.getcwd()`，**没读 `agent.meta["cwd"]`**。也就是说目录扫描已经按 agent 分开了，但 `skill` 工具真正去读正文时用的还是进程目录——要让 A/B 各自加载自己目录下的 skill，这里也要补上 `agent.meta["cwd"]` 优先，和 `on_pre_step` 对齐。

### 五、一句话串起来

```
启动：skill 插件 → 提供 skills 服务 + 注册 skill/create_skill 两个工具 + 挂 pre-step 监听
每轮：pre_step 扫 <agent cwd>/.dsh/skills → 把 name+description 作为一条注入的 user 消息写进日志
      → 请求体 tools 里带着 skill / create_skill 的 schema
模型：看到目录里匹配的 skill → 调 skill({name}) → 拿到 <skill_content> 正文 → 按正文执行
更新：目录变了下次 pre_step 自动替换旧目录消息；create_skill 写新文件即生效
```

---

## 第二部分：上下文臃肿分析与优化方案

### 六、现状的成本模型：臃肿臃在哪

注入目录每条只有两行，但三个放大因素让它在 skill 变多时变重：

1. **description 上限 500 字符**：`render_catalog_entries(description_max_length=500)`，一个 skill 写满就是 100+ token；50 个 skill 就是 5k+ token 常驻；
2. **目录消息进了 `session.log` 后一直在历史里**：不是每轮新插一条，但每次请求 `derive_messages()` 都会把它带上（靠 prompt cache 缓解）；
3. **目录变化会替换历史中间那条消息**：前缀一变，后面所有内容的 prompt cache 全部失效（DeepSeek 按前缀命中缓存）；多轮对话里频繁 `create_skill` 会明显变贵。

另外还有两个间接问题：

- **工具选择准确率**：工具/skill 越多，模型越容易选错或忽略；
- **工具 schema 本身也常驻**：目前只有 7 个内置工具没问题，但如果以后按 MCP 方式接入几十上百个工具，`tools` 字段的 schema 会同样膨胀。

### 七、业界做法（2025 年底起已成型）

| 做法 | 代表 | 核心思路 |
|---|---|---|
| **渐进披露（progressive disclosure）** | Anthropic Agent Skills（2025-10 发布，12 月成为开放标准） | 分三层：① 启动时只加载每个 skill 的 `name` + `description`（几十 token）；② 任务匹配时才读 `SKILL.md` 正文；③ 正文里引用的脚本/参考资料，用到哪份读哪份 |
| **工具检索 / 延迟加载** | Claude 的 `tool_search_tool`、OpenAI Responses API 的 `tool_search` + `defer_loading: true` | 工具定义默认不塞进上下文，只放一个“搜索工具”的 meta-tool；模型先搜（按名字/描述/参数描述匹配），搜到的工具才注入上下文。OpenAI 官方建议按 **namespace** 分组再延迟加载 |
| **命名空间分组** | OpenAI tool search、MCP server 粒度 | 上百个工具按域分组，模型按组搜索，而不是一次看全量 schema |
| **把工具变成代码（code execution with MCP）** | Anthropic（2025-11） | 不把工具 schema 全量给模型，而是把工具暴露成文件系统里的函数/文档，模型写代码 import，只读取用到的那几个定义；上下文里只剩代码和结果 |
| **语义检索（tool RAG）** | LangChain / LlamaIndex 等 | 对工具描述建向量索引，按用户意图检索 top-k 工具 schema 再注入 |
| **提示词缓存友好** | 各家通用 | 稳定不变的部分（系统提示、工具定义、目录）放前面并保持字节稳定，变化的部分追加在后面 |

共同规律：**“目录常驻、正文按需”只是第一层；再往上要把“目录”本身也做成可检索、可分组、可延迟加载的。**

### 八、pyagent 优化方案（按性价比排序）

pyagent 的架构很适合改——目录注入、工具 schema、restrict 都是现成的钩子。

#### P0：收紧目录本身（零架构改动，先做）

1. **压 description**：`render_catalog_entries` 的 `description_max_length` 从 500 降到 80–120 字（目录只需要“一句话判断该不该用”）；`when-to-use` 不进目录、只放正文。
2. **加总预算**：`render_catalog_message` 增加 `max_total_chars`（如 2000）与 `max_entries`（如 50），超出时按 rank 截断并追加一行提示“其余 N 个请用 skill_search 查找”。
3. **约定写法**：`SKILL.md` 的 `description` 写成“做什么 + 何时用”的一句话（≤ 100 字）。

估算：30 个 skill × 25 token ≈ 750 token，完全可接受；100 个就危险了。

**改动点**：`skill/render.py`（`render_catalog_entries` / `render_catalog_message` 增加参数）、`skill/plugin.py`（调用处传预算）。

#### P1：目录也改成「按需发现」

两种实现，二选一或都做：

- **A. `skill_search` 工具**：新增一个全局工具（`skill/tool.py`），入参 `query` / `limit`，内部 `SkillsService.snapshot()` 后按名字/描述做关键词匹配返回候选列表（name + description）；目录里只放“共 N 个技能，用 `skill_search` 查找”。模型先搜，再 `skill({name})` 加载正文。这就是 Claude/OpenAI tool search 的思路，只是把“工具”换成“skill”。
- **B. 按当前输入预筛目录**：`on_pre_step` 里用本轮用户消息与 skill 描述做关键词/向量匹配，只注入 top-k 相关目录（不改模型接口，最省钱，但可能漏召回；适合 skill 数量超过预算时启用）。

**改动点**：`skill/tool.py`（新增 `skill_search_tool` 并 `register`）、`skill/plugin.py`（`on_pre_step` 里按预算决定是“全量目录”还是“搜索提示”）、`skill/render.py`（渲染搜索提示语）。

#### P2：工具 schema 也支持延迟加载

`ToolsService.schemas(scope)` 是“给模型看哪些工具”的唯一出口，可在其上加一层：

- 注册 meta-tool `tool_search(query)`，返回匹配工具的 schema 文本，或通过 `tools/execute` 的 waterfall 把命中的工具临时加入当前 scope 的可见集；
- 非核心工具默认不进入可见集，按 namespace 分组挂在 `tool_search` 后面（项目里 `restrict(allow/deny)` 已证明“按 scope 过滤可见集”可行）。

**改动点**：`tools/registry.py` / `tools/service.py`（`schemas(scope)` 支持 deferred 组）、新增 `tools/tool_search.py`、`tools/plugin.py` 注册。

#### P3：别踩缓存坑——目录更新改「追加」而非「替换」

现在目录变了是替换历史中间那条消息 → 前缀缓存全失效。改成：

- 只在 `turn` 边界检查目录变化；变化时**追加一条新目录**（旧的自然过期），或给目录消息加版本号使其总落在历史尾部；
- 不变时一个字都不动（现在已做到）；
- 系统提示、工具 schema、目录放在请求最前面且保持稳定，可变的用户输入放后面——DeepSeek 的 prefix cache 命中率会高很多。

**改动点**：`skill/plugin.py: on_pre_step` 的替换分支（改为追加 + 保留旧目录消息，或在 `step()` 前统一处理）。

#### P4：顺手修的小坑

- `skill/tool.py: _current_cwd()` 增加 `run_ctx.agent.meta["cwd"]` 优先（与 `on_pre_step` 对齐）；
- `skill/registry.py` 的 `snapshot` 可加短 TTL 缓存（比如 2 秒），避免同一 turn 内多次 `pre_step` 重复扫盘；
- 目录注入消息的 `source="injected"` 已在日志里，可考虑在 `derive_messages()` 时只保留最近一条目录消息，减少历史残留（配合 P3 的追加策略）。

### 九、实施顺序与验收

| 阶段 | 改什么 | 验收 |
|---|---|---|
| P0 | `skill/render.py`、`skill/plugin.py` | 构造 100 个假 skill：目录消息总字符 ≤ 预算；description 被截到 120 字内；`test_skill.py` 原有断言不破 |
| P1 | `skill/tool.py`、`skill/plugin.py` | 目录只含搜索提示时，模型可调 `skill_search("review")` 命中 `code-review`，再调 `skill("code-review")` 拿到正文；原“目录直接列出”的默认行为在 skill 少时不变 |
| P2 | `tools/*` | 注册 30 个测试工具后，`schemas(scope)` 只含核心工具 + `tool_search`；`tool_search` 命中后可执行 |
| P3 | `skill/plugin.py` | 模拟两次目录变化：历史中不出现中间节点被替换；前缀缓存（可用 `derive_messages()` 前缀对比）保持稳定 |
| P4 | `skill/tool.py` 等 | A/B 各自 cwd 下的同名 skill 能各自加载到自己的正文 |

**兼容性**：P0 只加参数、默认行为不变；P1 默认阈值以下仍走原“全量目录”路径，只有超过阈值才切搜索模式；P2 的 deferred 组默认关闭。
