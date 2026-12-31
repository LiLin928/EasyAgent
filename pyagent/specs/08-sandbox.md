# 模块 08：沙箱（sandbox）

- 目录：`pyagent/sandbox/`
- 服务：`ctx.sandbox`、`ctx.sandbox_policy`
- dsh 对应：`packages/sandbox/sandbox/`、`packages/sandbox/sandbox-local/`
- **本模块的核心是"改写 argv"，不是"拦截系统调用"**

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 按模式生成受限的 argv | 命令本身做什么 |
| 探测平台后端可用性 | 进程怎么 spawn（subprocess 管） |
| （Linux）拼装 bwrap 参数 | 审批怎么问人（approval 管） |
| （Linux）调用 Landlock 启动器 | 文件怎么读写（fs 管） |

一句话：**把一条命令包装成"只能产生指定文件效果"的命令。**

---

## 2. 定位：同世界限制（same-world confinement）

必须先说清它不是什么东西：

> **same-world confinement**：进程仍与宿主共享内核与文件系统。需要整个环境隔离时，用容器、microVM 或远程执行器。

| 管 | 不管 |
|---|---|
| 文件写入效果 | 网络访问 |
| （Linux）进程可见性（PID namespace） | 读取权限 |
| 写白名单 | 系统调用白名单 |

**这不是谦辞，而是刻意的能力边界**。宣称"沙箱"却给人虚假安全感，比不宣称更危险。

对应 dsh 的 `SAFETY.md`：沙箱与审批只**降低**风险、不保证隔离，**不得作为不可信工作负载的唯一安全控制**。

---

## 3. 三种模式

```python
SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]
```

| 模式 | 含义 | 是否到达 sandbox 服务 |
|---|---|---|
| `read-only` | 不写，只读 | 是 |
| `workspace-write` | 只写工作区 + 后端承诺的临时区 | 是 |
| `danger-full-access` | **不调用 `ctx.sandbox`**，直接 spawn | **否** |

**`danger-full-access` 是"完全不经过沙箱"**，而不是"沙箱的一个模式"。这个区分在代码里很重要：工具层判断是否需要 wrap。

---

## 4. 核心机制：改写 argv

```python
# 对应 dsh: packages/sandbox/sandbox/src/index.ts:177
from abc import ABC, abstractmethod

class SandboxBackend(ABC):
    @abstractmethod
    def supports(self, mode: str) -> bool: ...

    @abstractmethod
    async def confine(self, argv: list[str], policy: "SandboxPolicy",
                      signal: "CancelToken | None" = None) -> "ConfinedArgv":
        """
        输入是原始 argv，输出是"改用 new_argv spawn"。
        失败抛 SandboxUnavailableError，绝不返回未包装的 argv。
        """

@dataclass(frozen=True)
class ConfinedArgv:
    argv: tuple[str, ...]
    mode: str               # ConfinedSandboxMode
    # enforcement 完整度，见第 6 节
    enforcement: Literal["full", "partial"]
    backend: Literal["bwrap", "landlock", "none"]
```

### 4.1 调用链

```
tool-bash
  → ctx.shell (bash-sandbox).resolve(request) → ShellExecSpec
  → ctx.sandbox.confine(argv, policy)
       │
       ▼
   受限 argv（如 bwrap --ro-bind / / --bind ws ws -- bash -c "..."）
       │
       ▼
   ctx.subprocess.spawn(受限 argv)
```

### 4.2 为什么用"改写 argv"而不是"运行时拦截"

| 方案 | 优点 | 缺点 |
|---|---|---|
| **改写 argv**（本实现） | 不依赖内核模块或 LD_PRELOAD；可移植；命令行为不变 | 只保护经过包装的出口 |
| 拦截 syscall（seccomp） | 不可绕过 | 平台特定、复杂、难调试 |
| 容器 | 完整隔离 | 重，且无法"同世界" |

**关键前提：所有执行都必须经过 `ctx.subprocess`。** 只要有一条旁路（比如插件直接 `asyncio.create_subprocess_exec`），沙箱就形同虚设。这需要在代码审查里守住。

---

## 5. 逐平台选择链

```python
# 对应 dsh: packages/sandbox/sandbox-local/src/index.ts
import sys

def select_backend(platform: str) -> list[SandboxBackend]:
    match platform:
        case "linux":  return [BwrapBackend(), LandlockBackend()]
        case "darwin": return []                 # 本实现不做
        case "win32":  return [WinAclBackend()]  # Windows ACL 受限令牌（partial，见 §5.2）
        case _:        return []
```

### 5.2 Windows ACL 受限令牌后端（Win32 ctypes，M9.5 补齐）

Windows 没有 bwrap/landlock，但有等价的 Win32 机制（dsh 同名后端
`packages/sandbox/sandbox-windows-acl/` 也走这条路），Python 用 `ctypes` 直接调：

1. **write SID**：由 canonical workspace 路径 sha256 派生的 `S-1-4-x-y`（每 workspace 同 SID）
2. **授权**：`SetEntriesInAclW` + `SetNamedSecurityInfoW` 给目录加「该 SID FullControl」ACE，
   并 `AddMandatoryAce` 打 **Low integrity** 标签（`AddMandatoryAce` 的 `MandatoryLabelRid=1`）
3. **受限令牌**：`CreateRestrictedToken(WRITE_RESTRICTED)`，限制 SID 列表 =
   `[logon SID, EVERYONE] + write SIDs`（**不能缺 logon SID/EVERYONE**，否则 DLL 初始化
   0xC0000142 失败；也不能加 Authenticated Users/INTERACTIVE）
4. **Low 完整性**：`SetTokenInformation(TokenIntegrityLevel)` 降为 Low（`S-1-16-4096`）
5. **DefaultDacl**：给令牌默认 DACL 加该 SID 的 FullControl（受限进程建管道需要）
6. **启动**：`CreateProcessAsUserW` 起真正的命令（stdin/stdout 继承 launcher 的管道）
7. **enforcement = partial**：只治理写入/删除，读不受限（与 dsh 的 Windows 边界相同）

`confine()` 返回的 argv 是 launcher：`python -m pyagent.sandbox.win_acl <base64-json>`；
父进程（`create_subprocess_exec`）只看得到这个 launcher，由它在内部建受限令牌起真命令。
无 Win32 API / 探针失败 → 照旧 `SandboxUnavailableError`（fail-closed）。

### 5.1 功能性探针（不是存在性检测）

```python
# 对应 dsh: defaultProbeBwrap()
from subprocess import run as sync_run   # 仅探针用同步，任务路径用异步

def probe_bwrap(timeout_ms: int) -> bool:
    probe = sync_run(
        ["bwrap", *bwrap_profile_args(mode="read-only", workspace_root="/"), "--", "true"],
        timeout=timeout_ms / 1000,
        capture_output=True,
    )
    return probe.returncode == 0
```

**关键**：不是"检测到二进制存在就算能用"，而是**用真实 profile 跑一次**。

dsh 注释解释得清楚：某些环境下 seatbelt 存在但不可用，功能性探针才会正确判定 `unusable`。

### 5.2 探针结果缓存

```python
class BwrapBackend(SandboxBackend):
    def __init__(self, timeout_ms: int) -> None:
        self._timeout_ms = timeout_ms
        self._probe_cache: bool | None = None

    async def _probe(self) -> bool:
        if self._probe_cache is None:
            self._probe_cache = probe_bwrap(self._timeout_ms)
        return self._probe_cache
```

探针开销不小（启动一个进程），所以缓存。但**每次新建 provider 都重新探测**，因为环境可能变。

---

## 6. `full` 与 `partial`：把不确定当事实报出来

```python
# 对应 dsh: sandbox/src/index.ts:56
# enforcement 完整度：partial 表示当前平台只治理了模式承诺的子集
enforcement: Literal["full", "partial"]
```

| 后端 | enforcement | 缺口 |
|---|---|---|
| bwrap | `full` | 无 |
| Landlock | `partial` | 依赖内核 ABI 版本；老内核可能不强制 |
| 无后端 | 报错 | — |

**消费者可以据此做判断**：要求绝对边界的场景可以拒绝 `partial`，或向用户暴露差异。

这是整个项目里最清醒的一条设计：**不宣称统一保证**。

---

## 7. Linux / bwrap 后端

```python
# 对应 dsh: packages/sandbox/sandbox-local/src/profiles.ts
def bwrap_profile_args(policy: SandboxPolicy) -> list[str]:
    args = [
        "--ro-bind", "/", "/",          # 只读挂载宿主根
        "--dev", "/dev",                # 全新 /dev（不暴露宿主设备）
        "--unshare-pid",                # 私有 PID 命名空间 ★
        "--die-with-parent",            # 父进程死了自己跟着死
        "--proc", "/proc",
    ]
    if policy["mode"] == "workspace-write":
        for root in policy["writable_roots"]:
            args.extend(["--bind", root, root])    # 可写工作区
        args.extend(["--tmpfs", "/tmp"])           # 私有临时区
    return args
```

### 7.1 `--unshare-pid` 为什么加

**防止通过 procfs 的 magic link 绕过挂载限制。**

举个例子：`/proc/self/root/...` 或 `/proc/<pid>/cwd` 可以让你"穿过"挂载点。私有 PID 命名空间让 `/proc` 里看不到宿主进程，magic link 也无从指向。

这是一个**被真实攻击手法驱动**的设计细节，不是随手写的。

### 7.2 写白名单规范化

```python
# 对应 dsh: canonicalPath / writableRoots
import os

def writable_roots(policy: SandboxExecutionPolicy) -> list[str]:
    return [canonical_path(r) for r in policy["roots"]]

def canonical_path(p: str) -> str:
    # 必须取真实路径：bwrap 按解析后路径匹配，
    # macOS 上 /tmp 实际是 /private/tmp（同理会影响到 Linux 的 bind 目标）
    return os.path.realpath(p)
```

**不规范化会怎样**：如果传入 `/tmp/work`，实际解析为 `/private/tmp/work`，白名单匹配失败，写入被拒——用户会以为是沙箱"太严"，实际是路径没对齐。

---

## 8. Linux / Landlock 回退

```python
class LandlockBackend(SandboxBackend):
    async def confine(self, argv, policy, signal=None) -> ConfinedArgv:
        launcher = landlock_launcher_path()          # 来自原生 addon（本实现无）
        if launcher is None:
            raise SandboxUnavailableError("landlock launcher missing")

        ok = await landlock_probe(launcher)
        if not ok:
            raise SandboxUnavailableError("landlock unusable on this kernel")

        return ConfinedArgv(
            argv=(launcher, *landlock_grant_args(policy), "--", *argv),
            mode=policy["mode"],
            enforcement="partial",
            backend="landlock",
        )
```

### 8.1 本实现的简化选择

dsh 的 Landlock 启动器是一个 **298 行 C11 程序**（`native/system`），自带 UAPI 定义。本实现**不做原生扩展**，改为：

- 若系统有 `landlock-restrict` 之类的工具则调用；
- 否则**直接报 `SandboxUnavailableError`**。

**这是刻意的简化，且强化了 fail-closed**：没有可用的限制器，就拒绝执行，而不是无约束运行。

---

## 9. 无后端时：`SANDBOX_UNAVAILABLE`

```python
# 对应 dsh: 平台无 runner 时
raise SandboxUnavailableError(
    f'sandbox mode "{mode}" cannot be enforced on {sys.platform}: no available backend',
    mode=mode,
    platform=sys.platform,
)
```

**绝不返回未包装的 argv**。这是 fail-closed 的物理实现。

工具层拿到这个错误后，不重试、不降级，直接作为工具失败返回给模型。

---

## 10. 策略解析：`ctx.sandbox_policy`

```python
# 对应 dsh: packages/sandbox/sandbox-policy
@dataclass(frozen=True)
class SandboxPolicy:
    mode: str                               # ConfinedSandboxMode
    writable_roots: tuple[str, ...] = ()
    temp_roots: tuple[str, ...] = ()
```

`ctx.sandbox_policy` 负责**为每次调用解析策略**：

```python
class SandboxPolicyService(Service):
    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx, "sandbox_policy")

    def resolve(self, agent: "Agent") -> SandboxPolicy:
        mode = self._session_mode(agent) or self._default_mode
        return SandboxPolicy(
            mode=mode,
            writable_roots=tuple(writable_roots({"roots": [agent.meta["cwd"]]})),
        )
```

**职责分离**：`ctx.sandbox` 只负责"怎么限制"，`ctx.sandbox_policy` 负责"限制多少"。后者随会话可变（用户切换权限模式）。

---

## 11. 时序

```mermaid
sequenceDiagram
  participant Tool as tool-bash
  participant Shell as ctx.shell
  participant SB as ctx.sandbox
  participant BL as BwrapBackend
  participant SP as ctx.subprocess

  Tool->>Shell: resolve(request)
  Shell-->>Tool: ShellExecSpec（含 policy）
  Tool->>SB: confine(argv, policy)
  SB->>BL: probe()（缓存）
  alt 不可用
    BL-->>SB: throw SandboxUnavailableError
    SB-->>Tool: 失败（不降级）
  else 可用
    BL-->>SB: (argv=[bwrap,...], enforcement='full')
    SB-->>Tool: ConfinedArgv
  end
  Tool->>SP: spawn(confined.argv)
  SP-->>Tool: (exit_code, stdout, stderr, denied?)
  Note over Tool: denied=True 时输出 [sandbox: file access denied...]
```

---

## 12. 错误类型

```python
class SandboxUnavailableError(Exception):
    def __init__(self, message: str, *, mode: str, platform: str) -> None:
        super().__init__(message)
        self.mode = mode
        self.platform = platform
```

**与"命令被拒"区分**：
- `SandboxUnavailableError` = 沙箱**坏了**（系统问题）
- `denied: True` 在结果里 = 命令**被拒**（策略结果）

这两者的后续处理完全不同：前者应上报运维，后者是模型可见的失败。

---

## 13. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| macOS Seatbelt 后端 | **不做**（`darwin` 返回空链 → fail-closed） |
| Windows ACL 受限令牌后端 | **已做**（`win_acl.py`，ctypes，enforcement=partial，见 §5.2） |
| C11 Landlock 原生 addon | 不做，改为外部工具或直接报错 |
| 每次 new provider 重新探测 | 简化为单次探测缓存 |
| `full`/`partial` 的细粒度差异 | 简化为两个值 |

---

## 14. 验收标准

1. **read-only**：`bash "echo hi > /tmp/x"` → 被拒，输出含 `[sandbox: file access denied under read-only mode]`。
2. **workspace-write 允许写工作区**：`bash "echo hi > ./x"` 成功。
3. **workspace-write 拒绝写外部**：`bash "echo hi > /etc/x"` 被拒。
4. **无后端 fail-closed**：模拟 `backends=[]` → 抛 `SandboxUnavailableError`，**命令未执行**。
   （Windows 上由 `WinAclBackend` 提供真实后端；探针失败时同样走 fail-closed。）
5. **danger-full-access 不包装**：argv 原样传给 subprocess。
6. **探针功能性**：用一个存在但不可用的假 bwrap → 判定 `unusable`，不误判为可用。
7. **路径规范化**：传入带符号链接的工作区路径，白名单匹配成功。
8. **enforcement 上报**：bwrap 时 `full`，landlock 时 `partial`。
9. **PID 隔离**：`bash "ls /proc"` 的结果不含宿主进程（受环境限制，可选）。

**第 4 与第 6 条最能验证 fail-closed 是否落实**。

---

## 15. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `SandboxBackend.confine()` | `packages/sandbox/sandbox/src/index.ts:177` |
| `enforcement` | `packages/sandbox/sandbox/src/index.ts:56` |
| 平台选择链与探针 | `packages/sandbox/sandbox-local/src/index.ts:2,68-112` |
| bwrap profile | `packages/sandbox/sandbox-local/src/profiles.ts` |
| 路径规范化 | `packages/sandbox/sandbox/src/roots.ts:52` |
| 策略服务 | `packages/sandbox/sandbox-policy/` |
| Landlock 原生实现 | `native/system/`（C11） |
| 安全声明 | `SAFETY.md` |

---

## 13. Sandbox 六项功能补齐（2026-12-31）

依据 `../sandbox-check.md` 第 3 节的补齐建议实现（P0/P1/P2）：

| 项 | 实现 | 位置 |
|---|---|---|
| 环境变量最小化 | `scrubbed_env()` 只保留 `PATH` 等白名单（`ENV_KEEP`），剔除 `KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL/API/AUTH`；`bash` 子进程与 `win_acl` launcher 都传最小 env | `sandbox/types.py`、`tools/builtin.py::_child_env`、`sandbox/win_acl.py::run_with_token` |
| 进程树强杀 | `start_new_session=True`（POSIX）+ `os.killpg`；Windows `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`；正常结束也 `_reap_group` 清理残留 | `tools/builtin.py::_kill_tree` / `_reap_group` |
| 资源上限 | Linux `preexec_fn` 设 `RLIMIT_AS`（默认 `max_memory_mb=512`）与可选 `RLIMIT_CPU`；配置来自 `sandbox_config` | `tools/builtin.py::_make_preexec` |
| 网络隔离 | `bwrap_profile_args` 默认加 `--unshare-net`；`SandboxPolicy.network=True` 放行；Windows `network_enforcement="none"` | `sandbox/backends.py`、`sandbox/types.py` |
| 读隔离收紧 | bwrap 只 `--ro-bind` `/usr /bin /lib /lib64 /etc` + `--proc /proc` + `--dev /dev`，不再 `--ro-bind / /`；`SolboxPolicy.extra_ro_roots` 逃生口 | `sandbox/backends.py::bwrap_profile_args` |
| 清理与快照 | `WinAclBackend.cleanup()` 删私有 temp（插件卸载时调用）；`snapshot_workspace` / `restore_workspace`（进程内，默认关闭，开关 `snapshot`）；命令失败/超时/非零退出时还原 | `sandbox/snapshot.py`、`sandbox/plugin.py`、`tools/builtin.py` |
| 绕过点修复 | 删掉 `_bash_exec` 的 `create_subprocess_shell` 回退；`write_file` 无 fs 服务时按 `sandbox_policy` 做写边界检查 | `tools/builtin.py` |

新增配置（`config/bundles/sandbox.yml`）：`scrub_env: true`、`max_memory_mb: 512`、`network: false`、`snapshot: false`。

已知限制：Windows 后端仍为 `enforcement="partial"`（只限写/删，读不受限）且不强制断网；快照仅进程内、不落盘；`max_cpu_seconds` 默认不限制。
