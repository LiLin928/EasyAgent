# 模块 09：审批（approval）

- 目录：`pyagent/approval/`
- 服务：`ctx.approval`
- dsh 对应：`packages/interaction/user-approval/`
- **本模块是全系统 fail-closed 的集中体现**

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 回答一个问题："这个动作能否继续？" | 动作本身该不该做（策略层管） |
| 提供封闭的结果集 | UI 怎么弹窗（前端管） |
| 记录审计事件 | 审批策略何时切换（会话设置管） |
| 汇总"谁在问"与"谁来答" | 什么算危险（工具管） |

一句话：**一个只回答"是/否/取消了/没人能答"的闸门。**

---

## 2. 核心概念：封闭四值 + 只放行一种

```python
# 对应 dsh: packages/interaction/user-approval
ApprovalOutcome = Literal[
    "allowed-once",   # 允许这一次
    "rejected",       # 明确拒绝
    "cancelled",      # 请求被取消
    "unavailable",    # 无人能答 / 应答者出错 / 不合规
]
```

**只有 `allowed-once` 放行。**

```python
# 对应 dsh: 调用方必须 fail-closed
outcome = await ctx.approval.request(ApprovalRequest(subject="bash", reason=reason))
if outcome != "allowed-once":
    return deny("approval not granted")
```

### 2.1 为什么是四个值而不是布尔

| 值 | 谁产生 | 调用方应做什么 |
|---|---|---|
| `allowed-once` | 人类点了"允许一次" | 执行 |
| `rejected` | 人类点了"拒绝" | 不执行，告知模型被拒绝 |
| `cancelled` | 请求被取消（如用户中断） | 不执行，告知"被取消" |
| `unavailable` | **无人能答 / 应答者抛错 / 应答者不合规** | 不执行，**视为拒绝** |

`rejected` 与 `cancelled` 分开的价值：模型需要知道"我被拒绝了"还是"这次取消了"。混在一起会让模型误判（如把取消当成拒绝，从而放弃正确方案）。

**`unavailable` 是关键**：它把"没有人回答"这个情况也收敛到封闭集合里，而不是让调用方去猜 `None` 是什么意思。

---

## 3. 数据结构

### 3.1 请求

```python
# 对应 dsh: ApprovalRequest
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

@dataclass(frozen=True)
class ApprovalRequest:
    id: UUID
    # 主体类型，用于 UI 分类展示
    subject: Literal["command", "file-write", "network", "custom"]
    # 给人类看的一句话说明
    reason: str
    # 关联的调用 id；参数不重复携带，见 3.2
    call_id: str | None = None
    # 申请的目标模式（用于提权场景）
    requested_mode: str | None = None
```

**品牌类型**：Python 没有 TS 的 branded type，用 `NewType` 或字符串前缀区分：

```python
from typing import NewType
ApprovalRequestId = NewType("ApprovalRequestId", UUID)
ToolCallId = NewType("ToolCallId", str)
SessionId = NewType("SessionId", str)
```

`NewType` 在运行期就是原类型，仅类型检查器（mypy/pyright）区分。**代价**：无法阻止字符串混用，需要约定 + 测试。

### 3.2 为什么请求里**不带工具参数**

这是 dsh 的一个刻意设计：

> 请求里故意不带工具参数，靠 `callId` 关联已经流式展示过的调用，避免二次渲染漂移。

**原因**：参数已经在 UI 上流式展示过了（`present_call` 渲染的卡片）。审批弹窗再带一份参数，会出现"两处显示不一致"的危险——用户以弹窗内容为准点允许，但实际执行的是另一份参数。

**用 `call_id` 关联，身份靠 id，不靠内容。**

### 3.3 结果记录

```python
@dataclass(frozen=True)
class ApprovalDecision:
    id: UUID
    outcome: ApprovalOutcome
    # 做出决定的人/系统，用于审计
    decided_by: Literal["human", "policy", "auto"]
```

---

## 4. 服务接口

```python
# 对应 dsh: ApprovalService
class ApprovalService(Service):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx, "approval")
        self._policy: dict[str, str] = {}

    async def request(self, req: ApprovalRequest,
                      session_id: SessionId | None = None) -> ApprovalOutcome:
        """
        只有一个方法：问"这个动作能否继续"。
        永不抛错 —— 任何异常都归一化为 'unavailable'。
        """
        # 1. 记录 asked（只入日志，不进模型上下文）
        self._audit("approval/asked", req)

        # 2. 会话级策略短路
        policy = self._policy.get(session_id) or "ask"
        if policy == "never":
            self._audit("approval/decided", ApprovalDecision(
                req.id, "rejected", "policy"))
            return "rejected"

        # 3. 问应答者（waterfall）
        outcome: ApprovalOutcome = "unavailable"
        try:
            answer = await self._ctx.events.waterfall(
                "approval/request", req, lambda: None)
            outcome = normalize_outcome(answer)
        except Exception:
            outcome = "unavailable"       # 应答者抛错 → 不可用

        # 4. 记录 decided
        self._audit("approval/decided", ApprovalDecision(req.id, outcome, "human"))
        return outcome
```

### 4.1 `normalize_outcome`：拒绝一切不合规

```python
def normalize_outcome(answer: object) -> ApprovalOutcome:
    if answer in ("allowed-once", "rejected", "cancelled"):
        return answer   # type: ignore[return-value]
    # None / 未知字符串 / 非字符串 / 其它 → 一律 unavailable
    return "unavailable"
```

**这就是 fail-closed 的具体实现**，而不是"没应答就当同意"。

> **注意**：Python 的 `in` 对非字符串不会抛错，但若传入不可哈希对象也没问题（tuple 比较）。要确保 `answer` 是 `str` 且属于白名单——用 `answer in {"allowed-once", "rejected", "cancelled"}` 集合匹配更安全。

---

## 5. 会话级策略：`ask` / `never`

```python
ApprovalPolicy = Literal["ask", "never"]
```

**关键**：`never` 在**服务内部**就返回 `rejected`，**不进入 waterfall**。

```python
if policy == "never":
    self._audit("approval/decided", ApprovalDecision(req.id, "rejected", "policy"))
    return "rejected"
```

**为什么这样更重要**：如果 `never` 只是一个"UI 不弹窗"的标记，那么后注册的监听者（尤其 `prepend` 的）仍能回答 `allowed-once`，绕过 `never`。

**在内核处短路**，任何应答者都没机会。

---

## 6. 审计事件：只入日志，不进模型上下文

```python
# 对应 dsh: approval/asked + approval/decided 成对
event_registry.register("approval/asked", ApprovalRequest)
event_registry.register("approval/decided", ApprovalDecision)
```

但这两个事件**不是 surface 事件**（不在 `SURFACE_EVENT_TYPES` 里），所以：

- 出现在会话日志中 → 可审计、可回放；
- **不进入 `derive_messages()`** → 模型看不到。

**为什么模型不需要知道**：模型不需要知道"我被批准过"，只需要知道"动作执行了"。把审批记录塞进上下文，只会浪费 token 并干扰推理。

**成对记录**：`asked` 与 `decided` 靠同一个 `ApprovalRequestId` 关联，构成完整的审计链。

---

## 7. 应答者：waterfall

```python
# 前端/CLI 注册应答者
async def answer(req: ApprovalRequest, next):
    answer = await ui.ask_user(title=req.reason, subject=req.subject)
    return "allowed-once" if answer else "rejected"

ctx.on("approval/request", answer)
```

**应答者可以：**

| 行为 | 结果 |
|---|---|
| 返回 `'allowed-once'` | 放行 |
| 返回 `'rejected'` | 拒绝 |
| 返回其他 | `unavailable` |
| 不调 `next()` | 链条短路（自己作答） |
| 调 `next()` | 委托给下一个应答者 |
| 抛错 | `unavailable` |

---

## 8. 提权请求（沙箱升级）

这是审批最复杂的使用场景。

```python
# 对应 dsh: packages/shell/tool-bash/src/index.ts:218
async def approve_escalation(
    requested_mode: str,
    justification: str,
    exec_: ToolRunContext,
    standing_policy: str,
) -> str:
    """
    Resolve a sandbox-escalation request through ctx.approval BEFORE
    execution, so the approval and the widening are one atomic decision.
    """
    # 申请当前已是 → 无需批准
    if requested_mode == standing_policy:
        return standing_policy

    # 阶梯校验：只能在封闭表内提权
    assert_escalation_allowed(standing_policy, requested_mode)

    outcome = await exec_.ctx.approval.request(ApprovalRequest(
        id=uuid4(),
        subject="command",
        reason=justification,
        call_id=exec_.call_id,
        requested_mode=requested_mode,
    ))
    if outcome != "allowed-once":
        raise PermissionError("sandbox escalation was not approved")
    # 只对这一次生效，不改变会话策略
    return requested_mode
```

### 8.1 封闭升级阶梯

```python
ESCALATION_LADDER: dict[str, tuple[str, ...]] = {
    "read-only":          ("workspace-write", "danger-full-access"),
    "workspace-write":    ("danger-full-access",),
    "danger-full-access": (),
}

def assert_escalation_allowed(frm: str, to: str) -> None:
    if to not in ESCALATION_LADDER[frm]:
        raise ValueError(f"cannot escalate from {frm} to {to}")
```

**三条关键约束**：

1. **阶梯是封闭的**：只能按表提权，不能跳级或反向。
2. **执行期校验，绝不写进工具 schema 的枚举** —— 否则等于教模型怎么申请提权。
3. **`allowed-once` 只对这一调用生效**，不改变会话策略。

### 8.2 第 3 条为什么最重要

**一次同意 ≠ 永久提权。**

错误做法：批准后把会话模式改成 `danger-full-access`。后果是一次偶然的同意，导致后续所有命令都无约束执行——这是同类系统最常见的安全事故。

正确做法：批准只作为**本次调用的参数**，下次调用回到默认策略。

---

## 9. 权限预设

```python
# 对应 dsh: ctx.permissionPresets
@dataclass(frozen=True)
class PresetSpec:
    sandbox: str
    approval: str
    label: str

DEFAULT_PRESETS: dict[str, PresetSpec] = {
    "default": PresetSpec("workspace-write", "ask", "工作区写入（每次询问）"),
    "full":    PresetSpec("danger-full-access", "never", "完全访问（不询问）"),
}
```

**两个旋钮是正交的**：

| 组合 | 语义 |
|---|---|
| `workspace-write` + `ask` | 有限制，每次都问 |
| `workspace-write` + `never` | 有限制，不问（自动按限制执行） |
| `danger-full-access` + `ask` | 无限制，但每次都征得同意 |
| `danger-full-access` + `never` | 无限制、不询问（最危险） |

打包成预设只是**给用户一个简单的选择面**，不改变底层两个独立旋钮。

---

## 10. 时序

```mermaid
sequenceDiagram
  participant Tool as tool-bash
  participant Apr as ApprovalService
  participant Log as Session
  participant UI as 应答者
  participant Human as 人类

  Tool->>Apr: request({subject, reason, call_id})
  Apr->>Apr: 生成 ApprovalRequestId
  Apr->>Log: append('approval/asked')
  Note over Log: 非 surface 事件 → 不进模型历史

  alt 会话策略 never
    Apr->>Apr: outcome='rejected' (policy)
  else 策略 ask
    Apr->>UI: waterfall('approval/request')
    UI->>Human: 弹窗展示
    Human-->>UI: 允许 / 拒绝
    UI-->>Apr: 'allowed-once' | 'rejected'
    Note over Apr: 抛错或无返回 → 'unavailable'
  end

  Apr->>Log: append('approval/decided')
  Apr-->>Tool: outcome
  Tool->>Tool: outcome=='allowed-once' ? 执行 : 拒绝
```

---

## 11. 错误处理

| 情形 | 结果 |
|---|---|
| 无应答者 | `unavailable`（→ 拒绝） |
| 应答者抛错 | `unavailable` |
| 应答者返回非法值 | `unavailable` |
| 用户关闭窗口 | 由应答者决定（应返回 `cancelled`） |
| 请求期间会话被取消 | 返回 `cancelled` |
| 审计事件写入失败 | **仍返回结果**（审计失败不应阻断业务，但要 log error） |

**最后一条需要判断**：审计写失败要不要 fail-closed？本实现选择"不阻断，但记 error"——因为审批的核心目的是"人可以拦住动作"，不是"审计完整性"。审计可以靠重试补偿。

---

## 12. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| `prepend` 答案者机制 | 不做（`never` 已在核内短路，不需要） |
| ACP 自动化桥接（机器决策） | 不做 |
| Auto review（自动审查模式） | 不做 |
| 审批策略持久化与回放 | 简化为会话内存字段 |
| 多视图（CLI / Web / IDE）应答者 | 只做 Web UI 一个 |

---

## 13. 验收标准

1. **四值收敛**：应答者返回 `None` / `"yes"` / `42` → 全部得到 `unavailable`。
2. **只放行 allowed-once**：其余三个值都导致工具不执行。
3. **策略短路**：会话策略 `never` + 注册一个总会答 `allowed-once` 的应答者 → 仍得到 `rejected`，且应答者**未被调用**。
4. **抛错归一化**：应答者抛错 → `unavailable`（不向上抛）。
5. **审计成对**：一次请求后日志中有 `approval/asked` 与 `approval/decided`，且 id 相同。
6. **不进模型历史**：`derive_messages()` 结果中不包含审批事件。
7. **阶梯封闭**：`read-only` 直接申请 `danger-full-access` 允许；`workspace-write` 申请 `read-only` 被拒。
8. **一次生效**：批准提权后，下一次同类调用回到默认模式（不发审批请求）。
9. **同模式免审**：申请当前已是模式 → 不弹窗。

**第 3 与第 8 条是关键**：它们分别验证"策略不可绕过"与"同不同意不永久提权"。

---

## 14. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `ctx.approval` | `packages/interaction/user-approval/src/index.ts` |
| `ApprovalOutcome` | 同上 |
| 策略短路 | 同上（`never` 在服务内返回 rejected） |
| 审计成对 | `approval/asked` + `approval/decided` |
| 提权调用 | `packages/shell/tool-bash/src/index.ts:218,482` |
| 升级阶梯 | 同上 `validateEscalationArgs` |
| 权限预设 | `packages/interaction/permission-presets/` |
| 文档 | `docs/subsystems/approval.md`、`docs/subsystems/permission-presets.md` |
