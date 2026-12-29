# 模块 05：提示词（prompt）

- 目录：`pyagent/prompt/`
- 服务：`ctx.system_prompt`
- dsh 对应：`packages/core/system-prompt/`

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 收集各模块贡献的提示词段落 | 段落具体写什么内容 |
| 按 order 排序并渲染 | 何时发送（agent 管） |
| 工具 schema 汇总 | 工具怎么执行 |
| 系统提示作为"历史节点 0"的协调 | 历史怎么推导（session 管） |

一句话：**把散在各处的提示词片段拼成一份完整系统提示，并管理它在历史中的位置。**

---

## 2. 核心概念：系统提示是历史节点，不是请求字段

这是 dsh 里最反直觉、也最有价值的设计。

**常规做法**：系统提示作为请求的 `system` 字段单独传给 API。

**dsh 做法**：系统提示作为会话历史中的一个 `system/message` 事件，成为**表面节点 0**。

```python
# 请求对象里没有 system 字段
@dataclass(frozen=True)
class LlmRequest:
    messages: tuple[Message, ...]     # 包含 system 作为第一条
    tools: tuple[ToolSchema, ...]
    # system: ...  ← 故意不存在
```

### 2.1 为什么这么做

因为 **前缀缓存（prefix cache）的命中取决于"前面的字节是否完全一致"**。把系统提示放进历史序列后，就能精细控制它在什么位置变化：

| 情形 | 行为 | 缓存影响 |
|---|---|---|
| 渲染文本不变 | 不追加任何事件 | **不变**，完整命中 |
| 文本变化，是节点 0 | **原地 replace** | 从第一个 token 起 miss |
| 路由支持 `in-history` 且同一 request series | 变化**追加在缓存历史之后** | 前缀到该点仍可复用 |
| 任何工具定义变化 | 记 `developer/message` | 从被改的 token 起失效 |

第三种情况最妙：如果 provider 支持，就把新的系统提示作为**历史中间的一条新消息**追加，而不是替换开头。这样前面已缓存的部分全都能复用。

### 2.2 代价

系统提示变更必须走"surface 逐节点 reconcile"，而不是简单字符串替换。复杂度上来了，但换到了可观测的缓存行为。

---

## 3. 数据结构

### 3.1 四类可注册物

```python
# 对应 dsh: ctx.systemPrompt 的四类注册物
from dataclasses import dataclass
from typing import Callable, Any

@dataclass
class PromptSection:
    """① 静态/动态段落"""
    name: str
    order: int
    text: str | Callable[[PromptContext], str]
    interpolate: bool = False
    # 独占：在 waterfall 之后恢复为唯一段。两个 complete 段即装配失败 —— 监听者无法篡改。
    complete: bool = False

@dataclass
class ContextSection:
    """② 运行时上下文（最后以 user 角色快照落地）"""
    name: str
    order: int
    text: Callable[[PromptContext], str]

@dataclass
class ToolProviderResult:
    """③ 工具提供者"""
    schemas: tuple[ToolSchema, ...]
    # restriction 之前的名字全集，用于区分"配置打错"与"故意隐藏"
    known_names: tuple[str, ...]

# ④ 变量（{{name}} 插值）
# variable(name, provider)
VariableProvider = Callable[[PromptContext], str]
```

### 3.2 装配结果

```python
# 对应 dsh: PromptAssembly
@dataclass
class PromptAssembly:
    sections: tuple[PromptSection, ...]
    contexts: tuple[ContextSection, ...]
    tools: ToolProviderResult
    variables: Mapping[str, str]
    # 保持未插值状态，渲染时才替换
```

**为什么保持未插值**：`refresh_context()` 可以在不重跑 provider 的情况下重新渲染上下文。如果提前插值，就失去了这个能力。

---

## 4. 顺序：集中分配

```python
# 对应 dsh: SECTION_ORDERS
SECTION_ORDERS = {
    "HARNESS_IDENTITY":         -1000,
    "DEPLOYMENT_PERSONA":           0,
    "PLAN_POLICY":                500,
    "TOOL_USAGE":                 1000,
    "TOOL_BASH":                  1100,
    "TOOL_FS":                    1200,
    "TOOL_SUBAGENT":              1300,
    "TOOLS_SDK":                  5000,
    "DELIVERABLE_REFERENCES":     9000,
    "HARNESS_SOURCE":            10000,
    "DEPLOYMENT_SUFFIX":         10200,
}

# 对应 dsh: CONTEXT_ORDERS
CONTEXT_ORDERS = {
    "WORKING_DIRECTORY":          100,
    "SANDBOX_POLICY":             110,
    "APPROVAL_POLICY":            115,
    "SUBAGENT_DELEGATION":        120,
    "HARNESS_SOURCE":             200,
}
```

**为什么要集中分配而不是让每个插件自己选数字**：否则会出现两个插件抢同一个 order，顺序依赖注册时机，不可预测。集中分配让顺序成为**设计决定**而非**运行时巧合**。

**注释里 dsh 的一句原话值得记住**：

> 进程相关路径与端点不进缓存前缀

意思是 `cwd`、`port` 这类每次可能不同的值，必须放在**上下文**（context）而不是**段落**（section）里——否则每次都会破坏缓存。

---

## 5. 装配流程

```mermaid
sequenceDiagram
  participant Agent
  participant Prompt as SystemPromptService
  participant Reg as 各插件
  participant Sess as Session

  Agent->>Prompt: assemble(ctx)
  Prompt->>Reg: 收集 sections（scope 遮蔽 global）
  Prompt->>Reg: 收集 contexts
  Prompt->>Reg: 收集 tool providers → (schemas, known_names)
  Prompt->>Reg: 收集 variables
  Prompt-->>Agent: PromptAssembly（未插值）
  Agent->>Prompt: render(assembly)
  Prompt->>Prompt: 替换 {{var}}
  Prompt-->>Agent: 渲染结果文本

  Agent->>Prompt: reconcile_system(session, text)
  alt 文本未变
    Prompt-->>Agent: 不追加任何事件
  else 文本变化且是节点 0
    Prompt->>Sess: append('system/message', surface_op=replace(0,0))
  else 支持 in-history 且同一 series
    Prompt->>Sess: append('system/message', surface_op=append)
  end
```

### 5.1 scope 遮蔽

同名段落：**scoped 遮蔽 global**。这是"按 agent 定制 persona"的机制。

```python
# 全局
ctx.system_prompt.section(PromptSection(name="persona", order=0, text="你是通用助手"))

# 某个 agent 的 scope 内
agent.ctx.system_prompt.section(PromptSection(name="persona", order=0, text="你是代码评审专家"))
# → 只有这个 agent 看到后者
```

### 5.2 `complete` 段落：防篡改

规则：**在 waterfall 之后，`complete=True` 的段被恢复为唯一段**。

- 只有一个 complete 段 → 其余段全被丢弃，系统提示就是它。
- 两个 complete 段 → **装配失败**（抛错），因为无法决定谁赢。

用途：部署方或 preset 想**完全接管**系统提示，且不允许子插件插入内容。如果不恢复，子插件注册一个监听者就能篡改。

---

## 6. `refresh_context`：准入刷新

```python
# 对应 dsh: refreshContext(assembly, ctx)
def refresh_context(assembly: PromptAssembly, ctx: PromptContext) -> str:
    # 只重算 runtime context 提供者
    # 不再跑 sections / tools / variables 的 provider 与 waterfall
    contexts = [c.text(ctx) for c in assembly.contexts]
    return join_context_sections(contexts)
```

**为什么这样做**：如果重跑全部 provider 与 waterfall，就可能在**已提交用户消息之后**改变 system 提示，破坏"已提交即不变"的前提。

上下文渲染后的形态（对应 dsh 的实际措辞）：

```
Current runtime context. This snapshot supersedes earlier runtime-context snapshots.

- Working directory: /home/user/project
- Sandbox mode: workspace-write
- Approval policy: ask
```

`supersedes`（取代）这个词很关键：模型据此知道新的覆盖旧的，不需要回头修复旧信息。

---

## 7. 工具 schema 汇总

```python
# ctx.system_prompt.tools(provider)
def provide_tools(ctx: PromptContext) -> ToolProviderResult:
    return ToolProviderResult(
        schemas=ctx.tools.schemas(agent_scope),
        known_names=ctx.tools.all_names(),   # restriction 之前的全集
    )

ctx.system_prompt.tools(provide_tools)
```

**`known_names` 的用途**：如果模型调用了一个不在 `schemas` 里、但在 `known_names` 里的工具，可以判断为**"本 scope 故意隐藏"**而非**"配置打错"**，给出更准确的错误。反过来，如果两个都不在，就是真正的"不存在的工具"。

---

## 8. 渲染细节

```python
import re

def render(assembly: PromptAssembly) -> str:
    parts = [
        interpolate(s, assembly.variables)
        for s in sorted(assembly.sections, key=lambda x: x.order)
    ]
    parts = [p for p in parts if p]

    if assembly.complete_index is not None:
        # complete 段独占
        return parts[assembly.complete_index]
    return "\n\n".join(parts)      # dsh 用两个换行


VAR_RE = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")

def interpolate(section: PromptSection, variables: Mapping[str, str]) -> str:
    if not section.interpolate:
        return section.text if isinstance(section.text, str) else section.text(...)
    return VAR_RE.sub(lambda m: variables.get(m.group(1), m.group(0)),
                      section.text if isinstance(section.text, str) else section.text(...))
```

**为什么用 `\n\n` 而不是 `\n`**：段落之间需要明确的空行分隔，否则模型容易把相邻段落读成同一段，影响指令遵循。

---

## 9. 一次完整的系统提示生命周期

```
第一次请求：
  reconcile_system(session, "你是助手...")
  → 文本从''变为非空 → 判定为节点 0 变更
  → append('system/message', surface_op=SurfaceReplace(0,0))
  → 表面节点：[0:system, 1:user]
  → 请求 messages = [system, user]

第二次请求（系统提示未变）：
  reconcile_system(session, "你是助手...")
  → 文本相同 → 不追加事件
  → 请求 messages = [system, user, assistant, tool-result, user]

第三次请求（cwd 变了，只影响 context）：
  refresh_context() → 上下文文本变化
  → 作为 user/message 追加（不碰 system）
  → system 节点 0 保持不变，缓存前缀完好

第四次请求（插件新增了工具）：
  → toolsChanged === True
  → append('developer/message', {tool-addition, headerSeq})
  → 从被改的 token 起缓存失效
```

**这个序列就是"system prompt 作为历史节点"的全部含义**，建议实现时用日志逐条对照。

---

## 10. 错误处理

| 情形 | 行为 |
|---|---|
| 两个 complete 段 | 抛 `MultipleCompleteSectionsError` |
| 变量未定义 | 保留 `{{name}}` 原文 + warn（不中止） |
| 工具 provider 抛错 | 记 warn，该 provider 的 schema 缺失，其余继续 |
| order 冲突 | 允许（同 order 按名字排序，保证确定性） |

**`order` 相同为什么按名字排序**：保证多次运行结果一致，而不是依赖 dict 迭代顺序。

---

## 11. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| `systemPromptUpdate` 的三种模式（`move`/`replace`/`in-history`）完整协商 | 只实现 `replace` 与 `in-history` |
| 逐节点 reconcile（多个 system 节点） | 简化为单节点（只有节点 0） |
| `request/header` 记录工具声明变化 | 简化：工具集固定，不记录 |
| MCP 段、结构化输出段 | 不做 |
| 段落内容预算校验 | 不做 |

---

## 12. 验收标准

1. **排序**：注册 order 为 100/0/500 的段，渲染结果按 0/100/500 排列。
2. **遮蔽**：全局注册 `persona`，scoped 再注册同名 → scoped 的生效。
3. **complete 独占**：一个 complete 段 → 其余段被丢弃。
4. **complete 冲突**：两个 complete 段 → 抛错。
5. **缓存行为**：连续两次 `reconcile_system` 文本相同 → 日志**不新增** `system/message`。
6. **节点 0**：首次 reconcile 时，system 消息在 `derive_messages()` 中位于位置 0。
7. **context 不进缓存前缀**：改变 cwd 后，`system/message` 数量不变，只追加 user 消息。
8. **变量插值**：未定义变量保留原文并 warn。

**第 5 与第 6 条是理解本模块的关键**。

---

## 13. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `ctx.systemPrompt` | `packages/core/system-prompt/src/index.ts` |
| `SECTION_ORDERS` / `CONTEXT_ORDERS` | 同上 |
| `complete` 段落 | `PromptSection.complete` |
| `refreshContext` | 同上 |
| `PromptAssembly` | 同上 |
| 系统提示作为节点 0 的决策 | `.agents/notes/implemented/architecture/2026-09-02-system-prompt-as-surface-node.md` |
