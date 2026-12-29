# 模块 02：配置装配（config）

- 目录：`pyagent/config/`
- 服务：`ctx.boot`
- dsh 对应：`packages/boot/app-boot/`、`vendor/include/`、`apps/cli/src/profile-boot.ts`

---

## 1. 模块职责

| 管 | 不管 |
|---|---|
| 读取 `cordis.yaml` | 插件本身的实现 |
| 应用多层 patch | 插件依赖解析（kernel 管） |
| 校验每个条目的 config | 服务注册（各业务模块管） |
| 输出最终条目列表供 kernel 挂载 | 运行时重载（HMR 不做） |

一句话：**把一堆 YAML 和 patch 文件，变成一个有序的插件条目列表。**

---

## 2. 核心概念：空根 + 有序 patch

这是 dsh 最有辨识度的设计，值得完整复刻。

**profile 的根配置永远是空数组**：

```yaml
# cordis.yaml 的根
[]
```

启动 = `boot(空的条目列表, 有序 patch 列表)`。所有插件都是被 patch **插入**进来的。

dsh：`apps/cli/src/profile-boot.ts:84`

```python
PROFILE_ROOT_CONFIG = "# dsh profile root — an empty entry list.\n[]\n"
```

**为什么这么做**：让"定制"退化成 diff。用户不需要复制整个配置文件，只需要写几行 patch 覆盖或插入。而且 patch 是按 `id` 定位的，与顺序无关。

---

## 3. 数据结构

### 3.1 条目（Entry）

```python
# 对应 dsh: vendor/include EntryOptions
from dataclasses import dataclass, field
from typing import Any

@dataclass
class Entry:
    """稳定 id，patch 靠它定位"""
    id: str
    """插件模块路径或包名"""
    name: str
    """传给插件的配置"""
    config: Any = None
    """是否禁用（残留但不加载）"""
    disabled: bool | str = False
    """分组：config 为子条目数组"""
    group: bool = False
    """来源记录（本实现增强）"""
    origin: "PatchOrigin | None" = None
```

### 3.2 补丁（Patch）

```python
# 对应 dsh: PatchOptions
@dataclass
class Patch:
    id: str | None = None          # 目标条目 id；insert 时可省略
    insert: list[Entry] | None = None
    name: str | None = None        # 断言：目标条目的 name 必须等于它
    config: Any = None
    disabled: bool | None = None
```

### 3.3 来源记录

```python
@dataclass(frozen=True)
class PatchOrigin:
    layer: Literal["bundle", "profile", "home", "overlay"]
    source: str     # 具体文件名或命令行参数
```

**`origin` 是本实现相对 dsh 的增强**：dsh 只 warn 不记录来源。加上来源后，`--dump-config` 能回答"这一行到底是谁写进来的"，对学习价值很大。

---

## 4. patch 应用算法

dsh：`vendor/include/src/index.ts:59-110`

```python
import copy

def apply_patches(entries: list[Entry], patches: list[Patch],
                  warn: Callable[[str], None]) -> list[Entry]:
    if not patches:
        return [copy.deepcopy(e) for e in entries]
    # 深拷贝：保证 patch 列表可重复应用、可回退
    data = copy.deepcopy(entries)

    # 建索引：递归进 group 的子条目
    index: dict[str, Entry] = {}
    def build_index(lst: list[Entry]) -> None:
        for e in lst:
            if e.id:
                index[e.id] = e
            if e.group and isinstance(e.config, list):
                build_index(e.config)

    build_index(data)

    for patch in patches:
        if patch.insert is not None:
            # ---- case 1: insert ----
            if patch.id:
                target = index.get(patch.id)
                if target is None:
                    warn(f'patch insert: entry "{patch.id}" not found')
                    continue
                if not target.group:
                    warn(f'patch insert: entry "{patch.id}" is not a group')
                    continue
                if not isinstance(target.config, list):
                    target.config = []
                target.config.extend(patch.insert)
            else:
                data.extend(patch.insert)
            # 关键：为本层刚插入的行建索引（同层后续 patch 才能命中）
            build_index(patch.insert)
            continue

        # ---- case 2: 非 insert 必须带 id ----
        if not patch.id:
            warn("patch: id is required for non-insert patches")
            continue

        # ---- case 3: 按 id 定位（支持 group 内子条目定位）----
        target = find_by_id(data, patch.id)
        if target is None:
            warn(f'patch: entry "{patch.id}" not found')
            continue
        if patch.name and target.name != patch.name:
            warn(f'patch: entry "{patch.id}" has name "{target.name}", expected "{patch.name}"')
            continue

        # ---- case 4: 整块替换 config（不合并）----
        if patch.config is not None:
            target.config = copy.deepcopy(patch.config)
        if patch.disabled is not None:
            target.disabled = patch.disabled

    return data
```

### 4.1 三个必须理解的点

**① `config` 是整块替换，不是深合并**

dsh 的 bundle 注释反复强调这句：

> A patch replaces the targeted row's whole `config` rather than merging into it, so a row whose value differs by mode does **NOT** live here.

**理由**：深合并会产生"不知道最终值是什么"的问题。整块替换意味着"谁最后写就是谁"，语义单一。代价是每个 bundle 必须**复述完整配置**。

> **Python 陷阱**：`patch.config` 必须 `copy.deepcopy` 后再赋给 `target.config`，否则多个条目会共享同一个 dict，改一个全变。

**② insert 后立即建索引**

这是 dsh 相对上游 Cordis 的本地修改（第 11 条）。没有它，bundle A 插入的行，bundle B 想配置它时会 `not found`。

**③ `name` 断言防止打错靶**

如果 `id` 被重命名，patch 会静默失效。加 `name` 断言后，名字不匹配会明确 warn 并跳过，而不是悄悄改错插件。

---

## 5. 层叠顺序

```python
@dataclass
class BootOptions:
    bundles: list[BundleSpec]        # 必需的第一层：基础 bundle 的 patch
    profile_patch: str | None = None  # profile 自己的 patch 文件
    home_patch: str | None = None     # home 级用户 patch
    overlays: list[str] = field(default_factory=list)  # 命令行 --patch
```

应用顺序（后者覆盖前者）：

```
1. bundle 层（按 bundles 声明顺序）
2. profile 的 cordis.patch.yml
3. $HOME/.pyagent/cordis.patch.yml
4. --patch 命令行参数（按出现顺序）
```

dsh：`packages/boot/app-boot/src/profile-context.ts:74`

```python
patches = copy.deepcopy([
    *read_bundle_patches(opts.bundles),
    *load_optional_patches(opts.profile_patch),
    *load_optional_patches(join(opts.home, "cordis.patch.yml")),
    *opts.overlays,
])
```

---

## 6. 内置 bundle

本实现内置三个 bundle，用来演示层叠：

| bundle | 内容 | 对应 dsh |
|---|---|---|
| `base` | kernel + session + llm + tools + agent + prompt（必备） | `dsh-base` |
| `sandbox` | 沙箱 + 审批 + fs（可选增强） | 部分 `dsh-base` |
| `web` | server + web UI | `dsh-web-app` |

```yaml
# bundles/base/cordis.patch.yml
- insert:
    - id: kernel
      name: ./plugins/kernel.py
    - id: session
      name: ./plugins/session.py
    - id: llm
      name: ./plugins/llm.py
    - id: tools
      name: ./plugins/tools.py
      config: { mode: 'native' }
    - id: agent
      name: ./plugins/agent.py
      config: { maxParallelToolCalls: 4 }
    - id: prompt
      name: ./plugins/prompt.py
```

三层叠加的实际效果演示：

```yaml
# profile 的 cordis.patch.yml —— 覆盖 agent 的并发数
- id: agent
  config: { maxParallelToolCalls: 2 }

# 但注意：整块替换，所以这里必须复述完整配置
```

**这正是"整块替换"的约束**：`{ maxParallelToolCalls: 2 }` 会丢掉 base 里的其它字段。所以 base 的 config 里应把默认值也写出来，pattern 才是安全的。

---

## 7. `--dump-config`：可观测性

```bash
python -m pyagent.cli --dump-config > composed.yaml
```

输出展开后的完整条目树，带来源注释：

```yaml
# 由 bundle(base) 插入 → ./plugins/agent.py
- id: agent
  name: ./plugins/agent.py
  config:
    maxParallelToolCalls: 4
  disabled: false
  # origin: bundle:base/cordis.patch.yml
```

**要求**：`--dump-config` 与真实启动**必须走同一条代码路径**。这是 dsh 的硬约束（用 `apply_patches` 单一实现保证），本实现同样遵守——如果两处各写一份，就会漂移。

---

## 8. 启动时序

```mermaid
sequenceDiagram
  participant CLI
  participant Boot as boot()
  participant Loader
  participant Kernel

  CLI->>Boot: --profile web --patch extra.yml
  Boot->>Boot: 读 profile 清单（bundles 列表）
  Boot->>Boot: 收集 bundle patches
  Boot->>Boot: 读 profile patch
  Boot->>Boot: 读 home patch
  Boot->>Boot: 读 overlays
  Boot->>Boot: apply_patches([], all_patches)
  Note over Boot: 得到展开后的条目列表

  loop 每个未禁用条目
    Boot->>Loader: import(name)
    Loader->>Kernel: ctx.plugin(mod.default, config)
  end

  Kernel->>Kernel: 依赖满足的逐个激活
  Boot->>CLI: 等待所有 fiber settle
  Boot->>CLI: readiness 报告（谁 loaded / 谁 pending）
```

**readiness 报告**很重要：启动后打印"哪些条目 pending、在等什么服务"，这是理解依赖驱动最直接的证据。

---

## 9. 错误处理

| 情形 | 行为 |
|---|---|
| YAML 语法错误 | 立即失败，打印文件与行号 |
| `id` 重复 | 失败（不允许两个同名条目） |
| patch 目标不存在 | **warn 不失败**（对齐 dsh：允许 patch 在旧版本上失效） |
| 条目 `name` 无法 import | 失败，但继续加载其余条目并汇总报告 |
| config 校验失败 | 该 fiber 进入 `FAILED`，不影响其它 |
| 循环依赖 | 全部留在 `PENDING`，readiness 报告里列出 |

**"patch 目标不存在只 warn"** 是 dsh 的取舍：用户升级 bundle 后旧 patch 可能失效，硬失败会让用户无法启动。代价是可能静默失效——所以要靠 `--dump-config` 核对。

---

## 10. 刻意简化声明

| dsh 有 | 本实现 |
|---|---|
| `!!js` 表达式（`disabled: !!js "!ctx.get('profileContext')"`） | **不做**，只支持字面量；需要条件时用 patch 层叠加 |
| HMR 配置热重载 | 不做（重启生效） |
| profile 自动初始化（首次从模板生成） | 简化：仓库自带 `cordis.yaml` |
| 多 profile（web/headless/sdk/acp） | 只做 `web` 一个 |
| `plugin-manager` 运行时装卸插件 | 不做 |
| 科目级的 required 审计 | 简化为 pending 报告 |

---

## 11. 验收标准

1. 空根配置 + 三个 bundle → 能生成完整条目树。
2. 四层 patch 依次覆盖，后者胜出。
3. `config` 整块替换：patch 只给部分字段时，其余字段**丢失**（预期行为，测试要断言它）。
4. 同层 patch 能定位到本层刚 insert 的行（验证"立即建索引"）。
5. `name` 断言不匹配时跳过并 warn，不误改。
6. `--dump-config` 输出与 `boot()` 内部条目**深比较相等**。
7. 删掉 `llm` 条目后，启动不崩溃，readiness 报告显示 agent 为 pending。

**第 7 条是验证"依赖驱动"的试金石。**

---

## 12. 与 dsh 源码对照索引

| 本模块 | dsh 源码 |
|---|---|
| `apply_patches()` | `vendor/include/src/index.ts:59` |
| 空根配置 | `apps/cli/src/profile-boot.ts:84` |
| 层叠顺序 | `packages/boot/app-boot/src/profile-context.ts:74` |
| profile 结构 | `packages/boot/app-boot/src/profile.ts:1-20` |
| profile 模板 | `packages/boot/app-boot/src/profile.ts:179` |
| bundle 声明 | 各 bundle 的 `package.json` 中的 `dsh.bundle.patch` |
| `mountRootInclude` | `packages/boot/app-boot/src/index.ts:743` |
