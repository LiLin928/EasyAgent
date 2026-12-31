# 模块 15：多项目（projects）

- 目录：`pyagent/src/pyagent/projects.py`（`Project` / `ProjectService` / `ProjectsPlugin`）
- 服务：`ctx.projects`
- 目标：多个项目（自增 `p1/p2…`）各用一组 A/B 智能体；项目间互不写；多项目并行；重启可恢复。

---

## 1. 模型

```python
@dataclass(frozen=True)
class Project:
    id: str     # "p1" / "p2" ...（自增，持久）
    root: str   # 项目根目录（绝对路径）
    name: str = ""
```

- **存储**：`<sessions_root>/projects.json`（`{"next_id": 3, "projects": [...]}`），写入用临时文件 + `os.replace`。
- **agent 实例**：懒加载——`ProjectService.handle(project_id, profile_id)` 第一次访问才建；
  session_id = `f"{project_id}/{profile_id}"`（如 `p1/A`），cwd = `<project.root>/<profile.cwd>`。
- **恢复**：agent 懒创建时 `AgentPlugin._ensure_session` 先 `sessions.get`，再 `sessions.open`（磁盘 JSONL），最后 `sessions.create`。

---

## 2. API（`ctx.projects` / `ProjectService`）

| 方法 | 说明 |
|---|---|
| `list() -> list[Project]` | 按 id 数值排序（p1, p2, …）；**不创建 agent** |
| `get(project_id)` | 按 id 取 |
| `find_by_root(root)` | 按根目录（规范化）找 |
| `create(root, name="") -> Project` | 自增 id（p1/p2）、建根目录、落盘；同路径复用已有项目 |
| `remove(project_id)` | 删记录 + 释放缓存（不删磁盘文件） |
| `open(project_id, profile_id="A") -> AgentHandle` | **懒加载**：首次建 agent；之后复用 |
| `handle(...)` / `agent(...)` | 同上别名（`agent` 返回 `.agent` 对象） |
| `loaded_agents(project_id)` | 已创建的 agent id 列表（不触发懒加载） |
| `close(project_id)` / `close_async` | 释放缓存 |
| `dispose_all()` | 全部释放 |

---

## 3. HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/projects` | 列出项目（不加载 agent） |
| `POST` | `/api/projects` | `{root, name?}`；**root 必填**（缺失 → 400）；返回 201 |
| `DELETE` | `/api/projects/{id}` | 删除项目记录 |
| `GET` | `/api/projects/{id}/agents` | 该项目已加载 agent id |
| `POST` | `/api/prompt` | body 带 `project`（缺省=旧行为）、`agent`（A/B，缺省 A） |
| `GET` | `/api/session?project=&agent=` | 会话（带 project 时按项目解析 agent） |
| `GET` | `/api/trace?agent=&project=` | 上下文快照 |
| `GET` | `/api/subagents?agent=&project=` | 子级目录 |
| `POST` | `/api/cancel` | body 带 `project` 可取消项目的 agent |

`WebRuntime.agent(agent_id, project=None)` / `session(...)` / `project_agent(...)` 负责路由：
有 `project` → `projects.agent(project, agent_id or "A")`（懒加载）；无 → 旧行为。

---

## 4. CLI

```bash
uv run python -m pyagent.cli --web --project "p1=D:/proj/a" --project "p2=D:/proj/b"
```

- `--project` 可重复，格式 `[ID=]PATH`（ID 省略则自动分配 p1/p2…）；
- 不给 `--project` → 旧的单 workspace 行为（`build_agents(ctx, workspace=./workspace)`，session A/B）。

---

## 5. 隔离与并行

- **写隔离**：每个项目的 agent `meta["cwd"] = <project.root>/<profile.cwd>`；
  `sandbox_policy.resolve` 的 `writable_roots` 即该 cwd；写其他项目目录会被 `is_within_roots` 拒绝（已有逻辑）；
  测试 `test_project_a_cannot_write_other_project` 覆盖。
- **并行**：每个 `pN/A` 是独立 `Agent`（独立 session / TurnLoop / inbox / cancel token），
  `TurnLoop` 各自 `asyncio.Task`，互不阻塞；`subagent` 的池按父级隔离。
  测试 `test_two_projects_run_in_parallel` 覆盖。
- **SSE**：事件按 `session_id` 过滤，前端用 `currentSessionId()`（`p1/A`）匹配。

---

## 6. 前端

- 顶栏「项目」下拉（`projects`）+ 「＋项目」按钮（表单：root 必填 + 可选显示名）；
- 选择项目后，`agent` 下拉（A/B）与发送都带 `project`；
- 会话恢复：切换项目/agent 时 `fetchSession(agent, project)` 重拉。

---

## 7. 验收标准

1. `create` 自增 `p1/p2`、持久化、同路径复用（`test_create_assigns_incrementing_ids_and_persists`）；
2. `list()` 不建 agent；首次 `handle()` 才建，缓存复用（`test_list_does_not_create_agents_lazily`）；
3. 项目 agent cwd 在项目内、`meta["project"]` 正确（`test_project_agent_cwd_is_inside_project`）；
4. 两个项目同 profile 不冲突（`test_two_projects_same_profile_do_not_conflict`）；
5. 项目间写隔离（`test_project_a_cannot_write_other_project`）；
6. 磁盘恢复（`test_session_restored_from_disk_on_lazy_load`）；
7. 两项目并行（`test_two_projects_run_in_parallel`）；
8. HTTP 路由 + project 参数 + 400/409（`test_project_http_routes`）。

---

## 8. 目录创建健壮性（2026-12-31 增补）

**问题**：`build_agent` 里 `cwd.mkdir(parents=True, exist_ok=True)` 裸调用，创建失败（`PermissionError: [WinError 5]` 等）
会一路抛到 ASGI 路由 → 500 堆栈；`POST /api/projects` 只在 `create` 阶段 catch，懒加载阶段没有。

**修复**：
- `agent_profiles.py`：
  - 新增 `ensure_dir(path)`：`mkdir(parents=True, exist_ok=True)`，失败抛 `ProjectDirError(path, reason)`
    （可读文案：权限不足/不是目录/路径不可用）；`build_agent` 用它替代裸 `mkdir`；
  - `ProjectDirError(RuntimeError)` 带 `path` / `reason` 字段。
- `projects.py`：
  - `create(root)`：`ensure_dir(root)` + `os.access(root, W_OK)` 校验（**不建 A/B 子目录**）；
    失败直接抛出（`POST /api/projects` 已有 catch Exception → 400 + 可读 error）；
  - `open()/agent()`：懒加载 `build_agent` 失败包装成 `ProjectDirError`，**失败不写入缓存**（下次可重试）。
- `server/app.py`：
  - 新增 `_project_dir_errors()`；`/api/prompt`、`/api/session`、`/api/trace`、`/api/subagents`、`/api/cancel`
    捕获 `ProjectDirError` → 返回 **409 + `{"error": "..."}`**（不再 500 堆栈）。
- 测试（`tests/test_projects.py` 增补）：
  - `test_create_auto_creates_root_and_agent_dirs`（root 不存在 → 自动建 root+A+B）；
  - `test_ensure_dir_errors_on_file_path`（root 是文件 → ProjectDirError）；
  - `test_create_project_root_is_file_returns_400`（POST 返 400 可读）；
  - `test_lazy_load_failure_returns_409_and_retries`（懒加载失败 409，且失败不缓存、重试成功）。

**使用提示**：项目 root 建议用项目目录（如 `D:\proj\myproject`），避免直接选盘符根（`D:\` 会在其下建 `D:\A`、`D:\B`）。


---

## 9. 目录语义：输入什么路径就是什么路径（2026-12-31）

项目 root 直接作为 A/B 的工作目录：

- `projects.create(root)` → 只建 `root` 本身，**不再建 `root/A`、`root/B`**；
- `build_agent(project_root=root, profile=...)` → `cwd = root`（不再拼 `<profile.cwd>`）；
  - A 的 `meta["cwd"]`、B 的 `meta["cwd"]` 都是这个 root；
- 旧的单 workspace 行为（`--workspace` / `build_agents`）**保持不变**：仍是 `workspace/A`、`workspace/B`。

验收：`tests/test_projects.py`
- `test_project_agent_cwd_is_inside_project`：cwd == root，且 `root/A` 不存在；
- `test_create_auto_creates_root_and_agent_dirs`：root 不存在时只建 root，不建 A/B。
