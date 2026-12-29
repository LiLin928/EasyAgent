# 模块 08：沙箱（sandbox）

- 目录：`src/sandbox/`
- 服务：`ctx.sandbox`、`ctx.sandboxPolicy`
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

```ts
export type SandboxMode = 'read-only' | 'workspace-write' | 'danger-full-access'
```

| 模式 | 含义 | 是否到达 sandbox 服务 |
|---|---|---|
| `read-only` | 不写，只读 | 是 |
| `workspace-write` | 只写工作区 + 后端承诺的临时区 | 是 |
| `danger-full-access` | **不调用 `ctx.sandbox`**，直接 spawn | **否** |

**`danger-full-access` 是"完全不经过沙箱"**，而不是"沙箱的一个模式"。这个区分在代码里很重要：工具层判断是否需要 wrap。

---

## 4. 核心机制：改写 argv

```ts
// 对应 dsh: packages/sandbox/sandbox/src/index.ts:177
export abstract class SandboxBackend {
  /** 模式是否受本后端支持 */
  abstract supports(mode: ConfinedSandboxMode): boolean

  /**
   * 输入是原始 argv，输出是"改用 newArgv spawn"。
   * 失败抛 SandboxUnavailableError，绝不返回未包装的 argv。
   */
  abstract confine(
    argv: readonly string[],
    policy: SandboxPolicy,
    signal?: AbortSignal,
  ): Promise<ConfinedArgv>
}

export interface ConfinedArgv {
  readonly argv: readonly string[]
  readonly mode: ConfinedSandboxMode
  /** enforcement 完整度，见第 6 节 */
  readonly enforcement: 'full' | 'partial'
  readonly backend: 'bwrap' | 'landlock' | 'none'
}
```

### 4.1 调用链

```
tool-bash
  → ctx.shell (bash-sandbox).resolve(request) → ShellExecSpec
  → ctx.sandbox.confine(argv, policy)
       │
       ▼
   受限 argv（如 bwrap --ro-bind / / --bind ws ws -- bash -c "...")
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

**关键前提：所有执行都必须经过 `ctx.subprocess`。** 只要有一条旁路（比如插件直接 `child_process.spawn`），沙箱就形同虚设。这需要在代码审查里守住。

---

## 5. 逐平台选择链

```ts
// 对应 dsh: packages/sandbox/sandbox-local/src/index.ts
export function selectBackend(platform: NodeJS.Platform): SandboxBackend[] {
  switch (platform) {
    case 'linux':  return [new BwrapBackend(), new LandlockBackend()]
    case 'darwin': return []                       // 本实现不做
    case 'win32':  return []                       // 本实现不做
    default:       return []
  }
}
```

### 5.1 功能性探针（不是存在性检测）

```ts
// 对应 dsh: defaultProbeBwrap()
function probeBwrap(timeoutMs: number): boolean {
  const probe = spawnSync('bwrap',
    [...bwrapProfileArgs({ mode: 'read-only', workspaceRoot: '/' }), '--', 'true'],
    { timeout: timeoutMs })
  return probe.status === 0
}
```

**关键**：不是"检测到二进制存在就算能用"，而是**用真实 profile 跑一次**。

dsh 注释解释得清楚：某些环境下 seatbelt 存在但不可用，功能性探针才会正确判定 `unusable`。

### 5.2 探针结果缓存

```ts
private probeCache: boolean | undefined
private async probe(): Promise<boolean> {
  if (this.probeCache !== undefined) return this.probeCache
  this.probeCache = probeBwrap(this.timeoutMs)
  return this.probeCache
}
```

探针开销不小（启动一个进程），所以缓存。但**每次新建 provider 都重新探测**，因为环境可能变。

---

## 6. `full` 与 `partial`：把不确定当事实报出来

```ts
// 对应 dsh: sandbox/src/index.ts:56
/** enforcement 完整度：`partial` 表示当前平台只治理了模式承诺的子集 */
readonly enforcement: 'full' | 'partial'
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

```ts
// 对应 dsh: packages/sandbox/sandbox-local/src/profiles.ts
export function bwrapProfileArgs(policy: SandboxPolicy): string[] {
  const args = [
    '--ro-bind', '/', '/',          // 只读挂载宿主根
    '--dev', '/dev',                // 全新 /dev（不暴露宿主设备）
    '--unshare-pid',                // 私有 PID 命名空间 ★
    '--die-with-parent',            // 父进程死了自己跟着死
    '--proc', '/proc',
  ]

  if (policy.mode === 'workspace-write') {
    for (const root of policy.writableRoots) {
      args.push('--bind', root, root)          // 可写工作区
    }
    args.push('--tmpfs', '/tmp')               // 私有临时区
  }
  return args
}
```

### 7.1 `--unshare-pid` 为什么加

**防止通过 procfs 的 magic link 绕过挂载限制。**

举个例子：`/proc/self/root/...` 或 `/proc/<pid>/cwd` 可以让你"穿过"挂载点。私有 PID 命名空间让 `/proc` 里看不到宿主进程，magic link 也无从指向。

这是一个**被真实攻击手法驱动**的设计细节，不是随手写的。

### 7.2 写白名单规范化

```ts
// 对应 dsh: canonicalPath / writableRoots
export function writableRoots(policy: SandboxExecutionPolicy): string[] {
  return policy.roots.map(root => canonicalPath(root))
}

function canonicalPath(p: string): string {
  // 必须取真实路径：bwrap 按解析后路径匹配，
  // macOS 上 /tmp 实际是 /private/tmp（同理会影响到 Linux 的 bind 目标）
  return fs.realpathSync(p)
}
```

**不规范化会怎样**：如果传入 `/tmp/work`，实际解析为 `/private/tmp/work`，白名单匹配失败，写入被拒——用户会以为是沙箱"太严"，实际是路径没对齐。

---

## 8. Linux / Landlock 回退

```ts
export class LandlockBackend extends SandboxBackend {
  async confine(argv, policy, signal): Promise<ConfinedArgv> {
    const launcher = landlockLauncherPath()      // 来自原生 addon
    if (!launcher) throw new SandboxUnavailableError('landlock launcher missing')

    const ok = await landlockProbe(launcher)
    if (!ok) throw new SandboxUnavailableError('landlock unusable on this kernel')

    return {
      argv: [launcher, ...landlockGrantArgs(policy), '--', ...argv],
      mode: policy.mode,
      enforcement: 'partial',
      backend: 'landlock',
    }
  }
}
```

### 8.1 本实现的简化选择

dsh 的 Landlock 启动器是一个 **298 行 C11 程序**（`native/system`），自带 UAPI 定义。本实现**不做原生扩展**，改为：

- 若系统有 `landlock-restrict` 之类的工具则调用；
- 否则**直接报 `SandboxUnavailableError`**。

**这是刻意的简化，且强化了 fail-closed**：没有可用的限制器，就拒绝执行，而不是无约束运行。

---

## 9. 无后端时：`SANDBOX_UNAVAILABLE`

```ts
// 对应 dsh: 平台无 runner 时
throw new SandboxUnavailableError(
  `sandbox mode "${mode}" cannot be enforced on ${process.platform}: no available backend`
)
```

**绝不返回未包装的 argv**。这是 fail-closed 的物理实现。

工具层拿到这个错误后，不重试、不降级，直接作为工具失败返回给模型。

---

## 10. 策略解析：`ctx.sandboxPolicy`

```ts
// 对应 dsh: packages/sandbox/sandbox-policy
export interface SandboxPolicy {
  readonly mode: ConfinedSandboxMode
  readonly writableRoots: readonly string[]
  /** 额外允许写的临时区 */
  readonly tempRoots?: readonly string[]
}
```

`ctx.sandboxPolicy` 负责**为每次调用解析策略**：

```ts
export class SandboxPolicyService extends Service {
  constructor(ctx: Context) { super(ctx, 'sandboxPolicy') }

  resolve(agent: Agent): SandboxPolicy {
    const mode = this.sessionMode(agent) ?? this.defaultMode
    return {
      mode,
      writableRoots: writableRoots({ roots: [agent.meta.cwd] }),
    }
  }
}
```

**职责分离**：`ctx.sandbox` 只负责"怎么限制"，`ctx.sandboxPolicy` 负责"限制多少"。后者随会话可变（用户切换权限模式）。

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
    BL-->>SB: {argv:[bwrap,...], enforcement:'full'}
    SB-->>Tool: ConfinedArgv
  end
  Tool->>SP: spawn(confined.argv)
  SP-->>Tool: {exitCode, stdout, stderr, denied?}
  Note over Tool: denied=true 时输出 [sandbox: file access denied...]
```

---

## 12. 错误类型

```ts
export class SandboxUnavailableError extends Error {
  name = 'SandboxUnavailableError'
  constructor(
    message: string,
    readonly mode: SandboxMode,
    readonly platform: string,
  ) { super(message) }
}
```

**与"命令被拒"区分**：
- `SandboxUnavailableError` = 沙箱**坏了**（系统问题）
- `denied: true` 在结果里 = 命令**被拒**（策略结果）

这两者的后续处理完全不同：前者应上报运维，后者是模型可见的失败。

---

## 13. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| macOS Seatbelt 后端 | **不做**（`darwin` 返回空链 → fail-closed） |
| Windows ACL 受限令牌后端 | **不做**（同上） |
| C11 Landlock 原生 addon | 不做，改为外部工具或直接报错 |
| 每次 new provider 重新探测 | 简化为单次探测缓存 |
| `full`/`partial` 的细粒度差异 | 简化为两个值 |

---

## 14. 验收标准

1. **read-only**：`bash "echo hi > /tmp/x"` → 被拒，输出含 `[sandbox: file access denied under read-only mode]`。
2. **workspace-write 允许写工作区**：`bash "echo hi > ./x"` 成功。
3. **workspace-write 拒绝写外部**：`bash "echo hi > /etc/x"` 被拒。
4. **无后端 fail-closed**：模拟 `process.platform='win32'` → 抛 `SandboxUnavailableError`，**命令未执行**。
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
