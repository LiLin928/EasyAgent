# 模块 14：子代理（subagent）

- 目录：`pyagent/src/pyagent/subagent/`
- 服务：`ctx.subagents`
- dsh 对应：`packages/subagent/`（简化：进程内 spawn / fork 两种 provider）

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| provider 注册表（`spawn` / `fork`）与 `ctx.subagents` | 子级模型的推理（llm 管） |
| 一次委派的 activation 生命周期（启动/结算/释放） | 父级轮次循环（agent 管） |
| 深度预算（`max_depth`）与活跃名额（`max_active_subagents`） | 子级权限沙箱（sandbox/approval 管） |
| 血缘事件（`subagent/catalog` 父级、`subagent/descriptor` 子级） | 会话日志持久化（session 管） |
| 结算通知回传（摘要）与相邻消息（`agent-message`） | 模型对话历史（session/loop 管） |

一句话：**让父级 agent 把任务委派给子 agent，子级后台跑完只回传“最终输出”，父级不被子级的中间步骤污染。**

---

## 2. 事件

| 事件 | 类型 | 载荷 | 说明 |
|---|---|---|---|
| `subagent/catalog` | 仅记日志（非 surface） | `SubagentCatalogData(child_id, label, mode, created_at, provider)` | 父级目录；`list_children` 只读它 |
| `subagent/descriptor` | 仅记日志（非 surface） | `SubagentDescriptorData(version, mode, provider, label, agent_provider, agent_model, depth, parent_session)` | 子级自己的描述 |
| `subagent/start` | 进程内 | `SubagentRunInfo(run_id, provider, child_id, local)` | activation 发布 |
| `subagent/end` | 进程内 | `SubagentRunEndInfo(..., stop_reason, last_assistant_message)` | 结算完成 |
| `subagent/provider-added` | 进程内 | provider 对象 | 注册表变更 |
| `subagent/provider-removed` | 进程内 | provider 名字 | 注册表变更 |

**血缘**：父级日志的 `subagent/catalog` + 子级日志的 `subagent/descriptor`；
`AgentRegistry` 额外维护运行期所有权（`owner_of` / `is_owned_by` / `children_of` / `roots`）。

---

## 3. 委派（`start_activation`）

`SubagentActivationSpec`：`parent` / `provider` / `request`（`SubagentRequest`）/ `delivery`（`parent` | `caller`）/ `child_id`（可选）。

流程：
1. `parent` 必须是 `ctx.agents.get(parent.id)` 的**同一活体**（否则 `UNAUTHORIZED`）；
2. 深度：`child_depth = 父级 delegation_depth + 1`；`resolve_max_depth` → 超限 `DEPTH_EXCEEDED`；
3. 容量：每棵 activation 树共享一个 `ActivationPool`；超限 `ACTIVATION_LIMIT_REACHED`（不排队）；
4. 生成 `child_id`（`sub-<uuid12>`；冲突 `DUPLICATE_CHILD`）；
5. provider `prepare_continuable` → `seed`（spawn 无，fork = 父级已完成轮次前缀）；
6. `ctx.agents.create(CreateAgentOptions(session_id, parent_agent, meta, options, setup, seed))`；
   - `setup` 写子级 `subagent/descriptor`、限制子级工具面、挂 `subagent:delegation` 上下文、
     子级 `approval` 策略钉 `never`；
7. 父级日志 append `subagent/catalog`；
8. `child.followup(UserMessage(prompt))` 交付任务；
9. settlement watcher：等子级 `when_idle()` 且无 owned children 且 inbox 空 → 结算。

返回值 `SubagentActivation(child_id, run_id, result_future, dispose)`：**立即返回**，不等子级跑完。

---

## 4. 结算与摘要回传

- `output = final_assistant_output(子级本次 activation 期间的事件)`：最后一个**非空** `assistant/message`
  的 content；否则累计文本流；都没有 → 空。
- `stop_reason`：子级最后一轮 `turn/end.kind` → `completed` / `aborted` / `max_tokens` / `error`；
  pre-step 拒绝 → `refusal`。
- 释放顺序：子级 `handle.dispose()` → 释放名额 → 从 activation 表移除 → 父级通知 → `emit(subagent/end)` → resolve `result_future`。
- `delivery == "parent"` 时父级收到 `UserMessage(source="subagent-settled")`：
  ```
  Background subagent <id> finished and will do no further work unless you send it more.
  Its closing message:
  <output 文本块>
  [Structured result: <json>]
  [<diagnostic>]
  ```
- `delivery == "caller"`：不通知父级，`result_future` 直接得结果。

---

## 5. 模型工具

| 工具 | 作用 | 说明 |
|---|---|---|
| `subagent` | 委派（spawn，全新上下文） | 立即返回 `started subagent <id>`；工具参数 `prompt` / `label` / `cwd` / `max_depth` |
| `subagent_fork` | 委派（fork，继承父级已完成轮次） | 措辞随 `inherits_parent_context` 变化 |
| `send_message` | 向直接父级/直接子级发消息 | 相邻校验；`source="agent-message"`，前缀 `Agent <id> sent a message:` |
| `interrupt_agent` | 中断子级当前轮次（保留 inbox） | 只允许祖先；`cancel({"kind":"parent"}, keep_inbox=True)` |
| `list_agents` | 列出直接子级（`id [status] — label`） | 读父级 catalog；状态来自在线 agent |

系统提示段落 `subagent:guidance`（order `TOOL_SUBAGENT=1300`）：
*"Start independent delegations with `subagent` together in one assistant message and continue useful work while they run."*

子级可见工具面：父级可见工具 − `{subagent, subagent_fork, send_message, interrupt_agent, list_agents}`。

---

## 6. 配置（base bundle）

```yaml
- id: subagent
  name: pyagent.subagent.plugin
  config:
    max_depth: 1
    max_active_subagents: 8
```

---

## 7. 与 dsh 的差异（已声明简化）

- 无 ACP / Codex / Claude Code / dsh-sdk 等进程外 provider（只做进程内 spawn / fork）；
- 无冷恢复（重启后不恢复子会话继续对话）；
- `output_schema` 结构化输出未实现（保留字段）；
- 无 `agentPreset` / 模型选择白名单；
- 深度/容量为进程内状态，不跨进程。

---

## 8. 验收标准

1. `spawn`：`start_activation` 立即返回；父日志有 `subagent/catalog`；子日志有 `subagent/descriptor`；子级完成后父级收到 `source="subagent-settled"` 的用户消息（含子级最后非空输出、不含子级工具调用）（`test_spawn_start_returns_immediately_and_notifies_parent` / `test_spawn_writes_descriptor_and_catalog`）；
2. 空 content 的 assistant 消息不覆盖更早输出；
3. `delivery="caller"` 不通知父级但 `result_future` 解析（`test_delivery_caller_does_not_notify_parent`）；
4. `subagent` / `send_message` / `interrupt_agent` / `list_agents` 已注册、guidance 段落存在（`test_subagent_tools_registered_and_guidance`）；
5. 深度超限被 `Deny` 且工具保持可见（`test_depth_zero_denies_next_level`）；
6. `max_active_subagents=1` 第二个 activation 抛 `ACTIVATION_LIMIT_REACHED`、结算后名额归还（`test_active_limit_rejects_second_and_releases`）；
7. 子级 `approval` 策略为 `never`、子级工具面不含委派/控制工具（`test_child_approval_policy_is_never` / `test_child_tools_exclude_delegation_tools`）；
8. `send_message` 只允许相邻；`interrupt_agent` 只允许祖先（`test_send_message_adjacent_only` / `test_interrupt_requires_ancestor`）；
9. `list_agents` 列出直接子级与状态（`test_list_agents_tool_lists_direct_children`）；
10. fork：seed = 父级最后一个 `turn/end` 之前的前缀，进行中的轮次不在子级；无已完成轮次时等价 spawn（`test_fork_provider_seed_is_completed_turn_prefix` / `test_fork_activation_seeds_child_history`）；
11. `subagent_fork` 工具在 fork provider 存在时注册（`test_fork_tool_registered_when_provider_present`）；
12. `GET /api/subagents?agent=` 返回直接子级（`test_agents_endpoint_returns_direct_children` in `test_server.py`）；
13. A 智能体的 `allow` 含 4 个新工具、B 不含（`test_build_agents_creates_ab_with_restricted_tools`）；
14. 计划模式的 `DEFAULT_READONLY_TOOLS` 含 `subagent` / `list_agents`。
