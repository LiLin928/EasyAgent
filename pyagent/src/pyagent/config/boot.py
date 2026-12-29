"""启动装配：层叠 patch → 条目树 → 挂载到 kernel。

对应 dsh: ``packages/boot/app-boot/src/profile-context.ts:74`` 的层叠顺序，
以及 ``apps/cli/src/profile-boot.ts:84`` 的「空根」约定。

**硬约束**：``--dump-config`` 与真实 ``boot()`` 必须走**同一条** ``compose()``
代码路径（规格 02-config §7）。
"""

from __future__ import annotations

import copy
import importlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pyagent.kernel import Context, Fiber, FiberState

from .patch import apply_patches, check_duplicate_ids
from .types import BootOptions, BundleSpec, Entry, Patch, PatchOrigin
from .yaml_loader import ConfigError, load_patch_file

logger = logging.getLogger(__name__)

# 空根：profile 的根配置永远是空数组（对应 dsh: apps/cli/src/profile-boot.ts:84）
PROFILE_ROOT_CONFIG = "# pyagent profile root — an empty entry list.\n[]\n"


@dataclass
class ComposedConfig:
    """层叠后的结果：条目树 + 过程中产生的警告。"""

    entries: list[Entry]
    warnings: list[str] = field(default_factory=list)

    def by_id(self, entry_id: str) -> Entry | None:
        """按 id 查条目（含 group 内子条目）。"""
        from .patch import find_by_id

        return find_by_id(self.entries, entry_id)

    def active_entries(self) -> list[Entry]:
        """返回未禁用的条目。"""
        return [e for e in self.entries if not e.disabled]


def compose(
    options: BootOptions,
    *,
    warn: Callable[[str], None] | None = None,
) -> ComposedConfig:
    """收集各层 patch 并应用到一个空根条目列表上。

    层叠顺序（后者覆盖前者，规格 02-config §5）：

    1. bundle 层（按 ``options.bundles`` 声明顺序）
    2. profile 的 ``cordis.patch.yml``
    3. ``$HOME/.pyagent/cordis.patch.yml``
    4. ``--patch`` 命令行覆盖（按出现顺序）
    """
    warnings: list[str] = []

    def _warn(msg: str) -> None:
        """收集并转发警告（记录到 warnings 列表）。"""
        warnings.append(msg)
        (warn or logger.warning)(msg)

    all_patches: list[Patch] = []

    # 1. bundle 层
    for bundle in options.bundles:
        try:
            patches = load_patch_file(bundle.patch_path, layer="bundle")
        except ConfigError:
            raise
        # 记录 bundle 名（--dump-config 溯源用）
        origin = PatchOrigin(layer="bundle", source=f"{bundle.name}:{bundle.patch_path}")
        for p in patches:
            if p.origin is not None:
                p.origin = origin
        all_patches.extend(patches)

    # 2. profile patch
    if options.profile_patch:
        all_patches.extend(load_patch_file(options.profile_patch, layer="profile"))

    # 3. home patch（可选；文件不存在时忽略 —— 对应 loadOptionalPatches）
    if options.home_patch:
        home_path = Path(options.home_patch)
        if home_path.exists():
            all_patches.extend(load_patch_file(options.home_patch, layer="home"))

    # 4. 命令行 overlay
    for overlay in options.overlays:
        all_patches.extend(load_patch_file(overlay, layer="overlay"))

    # 空根 + 有序 patch
    entries = apply_patches([], all_patches, _warn)

    # 检查重复 id（失败条件，规格 §9）
    check_duplicate_ids(entries, _warn)

    return ComposedConfig(entries=entries, warnings=warnings)


# ---------------------------------------------------------------------------
# --dump-config
# ---------------------------------------------------------------------------


def dump_config(composed: ComposedConfig) -> str:
    """把层叠后的条目树渲染为 YAML（带来源注释）。

    与 ``boot()`` 走同一条 ``compose()`` 路径 —— 输出与内部条目深比较相等。
    """
    import yaml

    lines: list[str] = []

    def emit_entry(e: Entry, indent: int) -> None:
        """递归输出一个条目及其 group 子条目（带来源注释）。"""
        pad = " " * indent
        origin = e.origin
        if origin is not None:
            lines.append(f"{pad}# origin: {origin.layer}:{origin.source}")
        lines.append(f"{pad}- id: {e.id}")
        if e.name:
            lines.append(f"{pad}  name: {e.name}")
        if e.config is not None:
            cfg_yaml = yaml.safe_dump(e.config, default_flow_style=True,
                                      allow_unicode=True, sort_keys=False).strip()
            # 多行时缩进
            if "\n" in cfg_yaml:
                lines.append(f"{pad}  config:")
                for ln in cfg_yaml.splitlines():
                    lines.append(f"{pad}    {ln}")
            else:
                lines.append(f"{pad}  config: {cfg_yaml}")
        if e.disabled:
            lines.append(f"{pad}  disabled: true")
        if e.group:
            lines.append(f"{pad}  group: true")
        if e.group and isinstance(e.config, list):
            for child in e.config:
                emit_entry(child, indent + 2)

    for entry in composed.entries:
        emit_entry(entry, 0)

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# boot()：把条目挂到 kernel
# ---------------------------------------------------------------------------


def resolve_plugin(entry: Entry) -> Any:
    """按 ``entry.name`` 导入插件对象。

    ``name`` 是 Python 模块路径，规则（对齐 dsh 的 ``mod.default``）：
    - 模块本身有 ``default`` 属性 → 用它
    - 否则用模块里的 ``PLUGIN`` 属性
    - 否则用模块本身（若它是可调用/有 apply 的插件对象）—— 由 kernel 规范化决定
    """
    module_path = entry.name or entry.id
    module = importlib.import_module(module_path)
    if hasattr(module, "default"):
        return module.default
    if hasattr(module, "PLUGIN"):
        return module.PLUGIN
    return module


@dataclass
class BootResult:
    """一次启动的结果。"""

    ctx: Context
    composed: ComposedConfig
    fibers: list[Fiber] = field(default_factory=list)
    failed: list[tuple[Entry, BaseException]] = field(default_factory=list)

    def readiness(self) -> list[dict[str, Any]]:
        """readiness 报告：每个条目在哪个状态（ACTIVE / PENDING / FAILED）。"""
        report: list[dict[str, Any]] = []
        for entry, fiber in zip(self.composed.active_entries(), self.fibers):
            report.append({
                "id": entry.id,
                "name": entry.name,
                "state": fiber.state.value,
                "inject": list(getattr(fiber, "inject", ())),
            })
        return report

    def pending(self) -> list[dict[str, Any]]:
        """readiness 报告中处于 pending 的条目。"""
        return [r for r in self.readiness() if r["state"] == FiberState.PENDING.value]


def boot(
    options: BootOptions,
    *,
    ctx: Context | None = None,
    warn: Callable[[str], None] | None = None,
) -> BootResult:
    """层叠配置并把每个**未禁用**条目挂载到 kernel。

    对应 dsh: ``packages/boot/app-boot/src/index.ts:1200 boot()``。

    - 条目 ``name`` 无法 import → 记录失败，但**继续**加载其余条目（规格 §9）
    - 条目 config 校验失败 → 该 fiber FAILED，不影响其它（kernel 行为）
    """
    composed = compose(options, warn=warn)
    root = ctx if ctx is not None else Context.root()

    result = BootResult(ctx=root, composed=composed)
    for entry in composed.active_entries():
        try:
            plugin = resolve_plugin(entry)
        except Exception as exc:  # import 失败
            result.failed.append((entry, exc))
            logger.warning("failed to import entry %r (%s): %s", entry.id, entry.name, exc)
            continue
        try:
            fiber = root.plugin(plugin, entry.config)
        except Exception as exc:
            result.failed.append((entry, exc))
            logger.warning("plugin %r failed to load: %s", entry.id, exc)
            continue
        result.fibers.append(fiber)

    return result
