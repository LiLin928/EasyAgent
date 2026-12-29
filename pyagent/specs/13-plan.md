# 模块 13：计划模式（plan）

- 目录：`pyagent/src/pyagent/plan/`
- 服务：`ctx.plan_mode`
- dsh 对应：`packages/plan/plan-mode`（简化：无会话投影子系统，状态从日志折叠）

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| `/plan`、`/plan off`、`/plan <message>` 命令解析 | 模型怎么思考/写方案（提示词引导） |
| `plan/mode` 事件的读写（空闲立即写入，运行中 pending） | 会话日志的持久化（session 管） |
| `plan_policy` 系统提示段落（激活时非空） | 系统提示装配（prompt 管） |
| `exit_plan_mode` 工具：校验方案 + 发起评审 | 审批往返的传输（approval + server 管） |
| `tools/pre-execute` 闸门：计划期间拒绝写/执行类工具 | 沙箱（sandbox 管） |

一句话：**让 Agent 先只读出方案，等用户批准后才允许执行。**

---

## 2. 状态与事件

| 事件 | 类型 | 载荷 | 说明 |
|---|---|---|---|
| `plan/mode` | 仅记日志（非 surface） | `PlanModeData(active: bool)` | 整值替换；最后一条生效；刷新/重连后从日志折叠恢复 |
| `plan/notice` | 仅记日志（非 surface） | `PlanNoticeData(kind, text)` | 命令/状态提示，只给 UI 看，不进模型历史 |

`PlanModeService.is_active(session)` 每次按日志最后一条 `plan/mode` 判断（日志是唯一真源），不依赖内存镜像。

### 进入/退出的时机

- **空闲**（`agent.status == 'idle'`）：立即 `session.append('plan/mode', ...)`；
- **运行中**（有 inbox 的真实 Agent）：记 pending，由 `agent/pre-step` waterfall 在下一个被接受的步骤前追加（追加失败不阻塞步骤，继续等待后续 pre-step）。

---

## 3. 命令（`/plan`）

由服务端 `POST /api/prompt` 识别（`ctx.try_resolve('plan_mode').consume_command(agent, text)`），
返回 `202 {"status": "plan-command"}`，**不再把命令文本当普通消息**：

| 输入 | 行为 |
|---|---|
| `/plan` | 进入计划模式（不产生用户消息） |
| `/plan <message>` | 进入计划模式 + 把 `<message>` 作为用户消息提交（空闲 `followup`，运行中 `steer`） |
| `/plan off` | 退出计划模式（运行中为 pending） |
| 其他文本 | 不消费，走原 `followup` 流程 |

`/planfoo` 这类前缀不算命令。

---

## 4. 系统提示段落 `plan_policy`

- `PromptSection(name='plan_policy', order=SECTION_ORDERS['PLAN_POLICY']=500, text=svc.policy_text)`；
- `policy_text(prompt_ctx)`：计划模式激活时返回配置的引导文（默认 `DEFAULT_SECTION`），否则返回空串（空段落不进入渲染）；
- 引导文要求：只读探索、方案以 `# ` 开头、包含 `## Changes` / `## Verification` / `## Risks`、调用 `exit_plan_mode` 提交、对话中的口头同意不算批准。

---

## 5. 退出工具 `exit_plan_mode`

始终注册（工具目录稳定），参数 `{ "plan": string }`（必填）。

执行（`PlanModeService.submit_plan`）：
1. 必须在计划模式内，否则抛错 `exit_plan_mode is only available in plan mode`；
2. `plan` 去空白后必须以 `# ` 开头，否则抛错（模型重试）；
3. 构造 `ApprovalRequest(subject='custom', reason='Plan review: ...', call_id, agent_id, review_kind='plan', plan=方案原文)`，`await ctx.approval.request(req, session_id=...)`；
4. 结果：
   - `allowed-once` → 退出计划模式（`set_active(agent, False)`），返回 `{approved: True}`，工具文本“Plan approved — carry out the plan starting with your next step.”；
   - `rejected` → 返回 `{approved: False, reason: 'rejected'}`，工具文本要求继续规划并再次提交；计划模式保持；
   - `cancelled` / `unavailable`（含超时）→ 返回 `{approved: False, reason}`，工具文本提示评审不可用；计划模式保持；
5. 无 `approval` 服务 → 抛错 `no approval channel is available to review the plan; send /plan off to leave plan mode`。

---

## 6. 工具闸门（`tools/pre-execute`）

计划模式激活时（按 `run_ctx.agent.session` 判断）：
- `exit_plan_mode` 放行；
- `readonly_tools`（默认 `read_file`、`glob`、`grep`、`skill`）放行；
- 其余工具：`enforce: deny`（默认）→ 返回 `Deny(reason='plan mode: tool ...')`；`enforce: ask` → 返回 `Ask(subject='custom', ...)` 走一次性审批。

---

## 7. 前端（Web）

- `web/src/reducer.ts`：`foldPlanMode(events)` 纯函数，从 `plan/mode`、`plan/notice` 折叠 `{active, pending, lastNotice}`（刷新/切换 agent 可恢复）；
- `web/src/App.vue`：
  - header 显示「计划模式 ×」徽章，点击发送 `/plan off`；
  - `approval` SSE 事件带 `review_kind === 'plan'` 时渲染**方案评审面板**：`<pre>` 展示方案全文、可选反馈输入框、「批准并开始执行」（`allowed-once`）/「继续修改」（`rejected`，带反馈时先以用户消息提交反馈）；
  - 普通工具审批保持原「允许一次 / 拒绝」弹窗。

---

## 8. 配置（base bundle）

```yaml
- id: plan
  name: pyagent.plan.plugin
  config:
    enforce: deny
    readonly_tools: [read_file, glob, grep, skill]
    # section: |   # 可选：覆盖默认引导文
    #   ...
```

---

## 9. 验收标准

1. `/plan <任务>` → `plan/mode {active:true}` + 任务消息入队（`test_plan_command_enters_and_queues_message`）；
2. `/plan off` → `plan/mode {active:false}`（`test_plan_off_leaves_mode_and_does_not_submit_message`）；
3. 运行中 `/plan` → 不立即 append，`agent/pre-step` 落成事件（`test_plan_during_running_turn_is_pending_until_pre_step`）；
4. 非计划模式调用 `exit_plan_mode` 报错（`test_exit_plan_mode_requires_plan_mode`）；
5. 无 `# ` 标题报错（`test_exit_plan_mode_requires_heading`）；
6. 批准 → `{approved:True}` 且退出计划模式（`test_exit_plan_mode_approval_roundtrip`）；
7. 拒绝/不可用 → 保持计划模式（`test_exit_plan_mode_rejected_keeps_plan_mode` / `test_exit_plan_mode_unavailable_keeps_plan_mode`）；
8. 计划模式拒绝写/执行类工具、放行只读工具（`test_guard_denies_write_tools_in_plan_mode` / `test_guard_allows_readonly_tools_in_plan_mode`）；
9. 状态可从日志折叠恢复（`test_state_folds_from_session_log`）；
10. `POST /api/prompt` 消费 `/plan` 命令（`test_plan_command_is_consumed_by_server` / `test_plan_off_command_is_consumed_by_server`）；
11. 方案评审 SSE 载荷带 `review_kind='plan'` 与方案原文（`test_plan_review_approval_payload_carries_plan_and_kind`）；
12. 计划模式激活、本 turn 未调 `exit_plan_mode` → `agent/turn-stopping` 兜底追加 `plan/notice` 并 steer 一条提醒（同一 turn 只提醒一次；已调过 / 评审挂起中 / 非计划模式不提醒）（`test_turn_stopping_nudges_once_per_turn` 等 4 条）；
13. 存在挂起评审时，`POST /api/prompt` 的「确认/批准/同意/…」→ `202 {"status":"plan-approved"}` 并 resolve 挂起 future（`test_prompt_confirm_routes_to_pending_plan_review`）；
14. 没有挂起评审时「确认」不当作批准，只追加 `plan/notice` 提示（`test_prompt_confirm_without_pending_review_is_rejected_with_notice`）；
15. 确认词路由在 `PlanModeService.confirm_plan_review` 中通过 `web_runtime.answer_approval` 完成（`test_confirm_plan_review_routes_to_answer_approval`）。

---

## 10. 已知限制

- 评审复用 `approval` 通道：5 分钟超时后返回 `unavailable`；刷新页面后未决的 `approval` 事件不重放（与既有工具审批一致）；
- 计划模式是“软引导（提示词）+ 硬闸门（写工具拒绝）”的组合；`enforce: ask` 可放宽为逐次审批；
- 无持久化评审队列（重启后未决评审丢失）；
- 文本「确认」只有在存在挂起评审时才会被路由为批准；若模型没调 `exit_plan_mode`，`turn-stopping` 兜底会先提醒它补交评审（同一 turn 一次），用户仍可输入 `/plan off` 退出。

## 11. 兜底提醒与确认词路由（2026-12-29 增补）

### `agent/turn-stopping` 兜底

- 监听者：`PlanModeService.on_turn_stopping(payload)`，`payload` 含 `{turn, signal, agent}`（`loop.py` 在 `agent/turn-stopping` 派发时补了 `agent`）。
- 触发条件：计划模式激活 + 本 turn 没有 `tool/call` 名为 `exit_plan_mode` + 没有挂起评审 + 本 turn 尚未提醒过。
- 动作：追加 `plan/notice`（“模型未通过 exit_plan_mode 提交方案评审，已提醒其提交方案。”），并 `agent.steer(UserMessage(source="injected", text="You have not submitted the plan for review yet. Call exit_plan_mode …"))`。
- 效果：`steer` 进入 `next_step`，`TurnLoop` 在 `if turn_ends is not None and not self.inbox.next_step` 判断处进入下一步（`target="next-step"`），模型收到提醒后补调 `exit_plan_mode`，随后弹出方案评审面板。
- `submit_plan` 批准后立即 `set_active(agent, False)` 并 `session.append('plan/mode', {active:false})`，保证后续请求是默认模式（即使该 turn 没有下一步）。

### 文本「确认」路由

- `PlanModeService.submit_plan` 在 `approval.request` 期间记录 `_pending_review_id[session_id] = req.id`，`finally` 清除。
- `POST /api/prompt`：若 `plan_mode.pending_review(session)` 存在且文本命中 `CONFIRM_WORDS`（确认/批准/同意/好的/yes/ok/approve/confirm…）→ `runtime.answer_approval(id, "allowed-once")`，返回 `202 {"status":"plan-approved"}`，不进用户消息；命中 `REJECT_WORDS` → `plan-rejected`。
- 没有挂起评审时，文本命中确认/拒绝词 → 追加 `plan/notice`（“当前没有待批准的方案；请让模型调用 exit_plan_mode 提交方案评审。”），返回 `202 {"status":"plan-no-review"}`。
- `WebRuntime.__init__` 通过 `try/except` 把自身 `provide("web_runtime", self)`，供 `confirm_plan_review` 调用 `answer_approval`。
