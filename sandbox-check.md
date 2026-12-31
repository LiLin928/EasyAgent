# Agent Sandbox 六大功能检查：概念解释 + EasyAgent（pyagent）实现盘点

> 日期：2026-12-31
> 参考实现：`D:\4-MyProject\dsh`（DeepSeek Harness）
> 被检查项目：`D:\4-MyProject\deepseek-harness\EasyAgent\pyagent`

---

## 0. 什么是 Agent Sandbox

Agent（智能体）本身只会输出文字，但"干活"要靠**执行环境**——它能启动命令、读写文件、访问网络。
Agent Sandbox 就是**装在执行环境外面的一层安全壳**：既让 AI 能动手，又不让它把宿主机搞坏。

下面六项是必配功能，按"基础能力 → 四类安全 → 工程底线"排列：

| # | 功能 | 一句话作用 |
|---|---|---|
| 1 | 受控的命令执行 | 让 AI 能起进程并拿回输出（基础能力） |
| 2 | 文件边界隔离 | 限定能读写哪些目录（安全 1） |
| 3 | 进程与资源控制 | 管住子孙进程、超时、内存/CPU（安全 2） |
| 4 | 环境变量与密钥隔离 | 别把 API key / token 泄露给命令（安全 3） |
| 5 | 网络访问控制 | 默认断网，或只放行白名单（安全 4） |
| 6 | 失败兜底与状态还原 | 失败即拒 + 产物清理/快照还原（底线） |

---

## 1. 六项功能逐条解释

### 1.1 受控的命令执行（基础能力）

**能做到什么**：替 AI 拉起命令执行环境，实时拿到 `stdout`、`stderr` 和退出状态码。

**为什么需要**：大模型只输出文字，必须通过这一层去"动手"；**所有安全限制也都挂在这个执行入口上**。

**通俗理解**：把"AI 输出的一句话"变成"机器上真正跑起来的一条命令"，同时把结果收回来给 AI 看。

> 对应实现：pyagent 的 `bash` 工具 + `tools/builtin.py::_bash_exec`。

---

### 1.2 文件边界隔离（核心安全 1）

**能做到什么**：精确划定"哪些目录能读、哪些目录能写、哪些地方完全看不见"。
deepseek harness 里区分 `read-only`（只读）与 `workspace-write`（只准写当前工作区和 `/tmp`，工作区外一律拦截）。

**为什么需要**：防止 AI 一条 `rm -rf` 或手滑写错路径把宿主机重要文件改坏，或者偷看 `~/.ssh` 等敏感目录。

**通俗理解**：给 AI 画一个"圈"——圈里随便动，圈外摸不到。

两种实现机制：
- **改写 argv**：把 `bash -c "…"` 包成 `bwrap --ro-bind / / --bind <ws> <ws> -- bash -c "…"`（Linux）。不是拦截系统调用，而是让命令一开始就在受限挂载里跑。
- **受限令牌**：Windows 上用 `CreateRestrictedToken` + Low integrity 给子进程降权。

> 对应实现：`sandbox/backends.py`（BwrapBackend / LandlockBackend）、`sandbox/win_acl.py`（Windows 受限令牌）、`sandbox/service.py::confine`、`fs/service.py::SandboxFsService._check_write`。

---

### 1.3 进程与资源控制（核心安全 2）

**能做到什么**：不仅能管住直接启动的命令，还能管住这个命令派生出来的**孙子进程**——
超时能连根强杀、主程序退出时子进程跟着一起销毁、限制内存和 CPU 占用。

**为什么需要**：防止 AI 写个死循环脚本或后台常驻进程（`nohup x &`、`python -c "while True: …"`），把整台机器的 CPU/内存吃光拖死。

**通俗理解**：不光要会杀"爸爸"进程，还要会杀"儿子、孙子"——因为 shell 里起的命令常常套了好几层。

**关键手段**：
- Linux：`start_new_session=True` 起新进程组，超时 `os.killpg(pgid, SIGKILL)`；
- Windows：`CREATE_NEW_PROCESS_GROUP` / Job Object；
- 资源：`resource.setrlimit`（RLIMIT_AS 内存 / RLIMIT_CPU CPU 时间）。

---

### 1.4 环境变量与密钥隔离（核心安全 3）

**能做到什么**：把宿主机上的敏感信息（`DEEPSEEK_API_KEY`、云服务密钥、账号 Token）挡在沙箱外面，
只给沙箱里放最基础的运行变量（如 `PATH`）。

**为什么需要**：只要宿主机环境变量透传进去了，沙箱里的脚本一句 `env` 就能把所有密钥打出来。

**通俗理解**：给子进程一个"干净的口袋"，里面只放必要的（PATH），而不是把整个宿主的钥匙串都塞进去。

---

### 1.5 网络访问控制（核心安全 4）

**能做到什么**：默认完全断网，或者只允许通过受控代理访问白名单域名；
进阶做法是由外部代理在转发时**动态注入鉴权头**——沙箱内部始终拿不到真实密钥。

**为什么需要**：断掉"把本地代码或敏感数据偷偷发到外部服务器"的通道。

**通俗理解**：要么不给网线，要么只给一根能连指定服务器的网线，而且钥匙在门口保安手里。

**关键手段**：bwrap 加 `--unshare-net`（彻底隔离网络命名空间）；或只允许访问指定的 HTTP 代理。

---

### 1.6 失败兜底与状态还原（工程底线）

**能做到什么**：
- 一方面**支持任务结束后清理临时产物或快照还原**（大家最常理解的那个"还原"功能）；
- 另一方面有一条更硬的底线——**Fail-Closed（失败即拒绝）**：如果沙箱本身启动失败或当前系统不支持，
  必须直接报错拒绝执行（deepseek harness 里对应 `SANDBOX_UNAVAILABLE`），
  **绝不允许静默退化成"无保护裸跑"**。

**通俗理解**："沙箱坏了就不许跑"——宁可报错，也不假装没事。

---

## 2. EasyAgent（pyagent）实现盘点

### 2.1 总表

| # | 功能 | 状态 | 说明 |
|---|---|---|---|
| 1 | 受控命令执行 | ✅ 做到 | `bash` 工具 → `create_subprocess_exec`，拿 stdout/stderr/exit_code；已去掉回退 `create_subprocess_shell` |
| 2 | 文件边界隔离 | ✅ 做到（写）/ ⚠️ 读隔离收紧（Linux bwrap 只挂必要目录，不挂 `/home`；Windows 仍 partial 只限写） | 三个后端 + 写边界检查；`write_file` 无 fs 服务时也做边界检查 |
| 3 | 进程与资源控制 | ✅ 部分做到 | 超时连根杀（`start_new_session`+`killpg` / `taskkill /T`）；Linux 默认 `RLIMIT_AS=512MB`；Windows 不做 rlimit |
| 4 | 环境变量与密钥隔离 | ✅ 做到 | `scrubbed_env()` 最小白名单，剔除 KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL/API；bash 与 win_acl 均生效 |
| 5 | 网络访问控制 | ✅ 部分做到 | bwrap 默认 `--unshare-net`；`SandboxPolicy.network=True` 可放行；Windows 后端 `network_enforcement=none` |
| 6 | 失败兜底与状态还原 | ✅ 做到（fail-closed + 清理 + 可选快照） | `SandboxUnavailableError` 不降级；`win_acl` 私有 temp 卸载清理；`snapshot` 开关（默认关）支持命令失败/超时/非零退出还原 |

### 2.2 详细证据

#### 1. 受控命令执行 ✅

`src/pyagent/tools/builtin.py::_bash_exec`：

```python
argv = ["bash", "-c", cmd] if os.name != "nt" else ["cmd", "/c", cmd]
...
proc = await asyncio.create_subprocess_exec(
    *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=cwd)
stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
return {"exit_code": proc.returncode, "stdout": ..., "stderr": ...}
```

- 由 `bash` 工具（`ToolDefinition`）暴露，`is_concurrency_safe=False`、`timeout_ms=30_000`；
- 有 `ctx.sandbox` / `ctx.sandbox_policy` 时先 `confine` 改写 argv，再 spawn；
- **缺口**：`FileNotFoundError` 分支会回退到 `create_subprocess_shell(cmd)`，**绕过沙箱包装**。

#### 2. 文件边界隔离 ⚠️

- `sandbox/backends.py`：
  - `BwrapBackend`（Linux，`enforcement="full"`）：`--ro-bind / /` + `--bind <ws> <ws>` + `--tmpfs /tmp` + `--unshare-pid` + `--die-with-parent`；
  - `LandlockBackend`（Linux 回退）：外部启动器 `landlock-restrict`，没有就 `SandboxUnavailableError`（fail-closed）；`enforcement="partial"`；
  - 选链：`linux → [bwrap, landlock]`、`win32 → [windows-acl]`、`darwin/其它 → []`。
- `sandbox/win_acl.py`（Windows，`enforcement="partial"`）：受限令牌 + 写 SID + Low integrity；**只治理写入/删除，读不受限**。
- `sandbox/service.py::SandboxService.confine`：按选择链逐个尝试，全失败抛 `SandboxUnavailableError`。
- `fs/service.py::SandboxFsService._check_write`：`read-only` 拒绝写入；`workspace-write` 下工作区外拒绝写入（`FS_SANDBOX_DENIED`）。
- **缺口**：`read-only` 模式对 bash 仍是 `--ro-bind / /`（可读整个宿主，`~/.ssh` 也能读）；Landlock 只是外部启动器（没装就不可用）；Windows 只覆盖写。

#### 3. 进程与资源控制 ❌

- `_bash_exec` 超时只 `proc.kill()` —— 杀的是 `bash -c` 的直接子进程，**其派生的孙子进程可能还活着**；没有进程组（`start_new_session` / `killpg`）；
- 没有 `resource` / 内存 / CPU 限制；
- `bwrap` 的 `--die-with-parent` 只保证 bwrap 自己随父退出（作用面有限）。

#### 4. 环境变量与密钥隔离 ❌

- `create_subprocess_exec` **没有传 `env=`** → 子进程继承 `os.environ`（含 `DEEPSEEK_API_KEY`）；沙箱里一句 `env` 即可打印；
- `win_acl` 的 launcher 也没有过滤环境变量；
- 没有任何 `env` 白名单 / 脱敏逻辑。

#### 5. 网络访问控制 ❌

- `sandbox/` 下 grep 不到 `network / socket / proxy`；
- `bwrap_profile_args` 没有 `--unshare-net`；
- 没有代理、没有域名白名单。

#### 6. 失败兜底与状态还原 ⚠️

- **fail-closed 做到了**：`SandboxService.confine` 无可用后端 → `SandboxUnavailableError`；`_bash_exec` 捕获后抛 `RuntimeError("[sandbox: unavailable] …")`，**不执行**；
- **没有**：临时产物清理、工作区快照、失败还原；`win_acl` 创建的私有 temp（`tempfile.mkdtemp(prefix="pyagent-sbx-")`）从不清理。

### 2.3 附：对 dsh 的差距（参考）

| 项 | dsh | pyagent |
|---|---|---|
| 1 命令执行 | ✅ | ✅ |
| 2 文件边界 | ✅（bwrap/Landlock/Windows ACL） | ⚠️ 写边界有，读隔离弱 |
| 3 进程/资源 | ✅（进程组 + 资源限制） | ❌ |
| 4 环境变量 | ✅（最小环境） | ❌ |
| 5 网络 | ✅（默认断网/白名单代理） | ❌ |
| 6 fail-closed | ✅ | ✅（清理/还原未做） |

---

## 3. 补齐建议（按收益/成本排序）

| 优先级 | 事项 | 改动点 | 收益 |
|---|---|---|---|
| P0 | **环境变量最小化** | `_bash_exec` 的 `create_subprocess_exec(..., env={...})`，从 `os.environ` 过滤掉 key/token 类变量，只留 `PATH`、`SystemRoot` 等基础项 | 堵住密钥泄露（一句 `env` 就全出） |
| P0 | **进程树强杀** | Linux `start_new_session=True` + `os.killpg`；Windows `CREATE_NEW_PROCESS_GROUP` / Job Object | 超时能连根杀，防死循环/常驻 |
| P1 | **网络隔离** | `bwrap` 加 `--unshare-net`；或提供白名单代理 | 断数据外泄通道 |
| P1 | **清理/快照还原** | 任务开始打工作区快照、结束/失败还原；清理 `win_acl` 私有 temp | 状态可恢复 |
| P2 | **读隔离** | `bwrap` 不 `--ro-bind / /`，只挂必要目录；`FileNotFoundError` 分支不绕过 sandbox | 防止偷看 `~/.ssh` |

---

## 4. 一句话总结

EasyAgent 的沙箱做到了 **"有边界地写 + 沙箱坏了就报错（fail-closed）"**，
但还缺 **"进程树与资源控制、环境变量/密钥隔离、网络访问控制、清理与还原"** 四块——
其中**环境变量最小化**和**进程组强杀**改动最小、收益最大，建议优先补。
