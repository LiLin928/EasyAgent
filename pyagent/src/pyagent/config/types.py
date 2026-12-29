"""配置装配的数据结构。

对应 dsh: vendor/include EntryOptions / PatchOptions，以及规格 02-config §3。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Literal

LayerName = Literal["bundle", "profile", "home", "overlay"]


@dataclass(frozen=True)
class PatchOrigin:
    """记录一个条目/一次覆盖来自哪一层哪一份文件（本实现增强，dsh 只 warn）。"""

    layer: LayerName
    source: str


@dataclass
class Entry:
    """一个插件条目（对应 dsh: EntryOptions）。"""

    id: str
    """插件模块路径或包名（可 import 的模块路径，如 'pyagent.kernel'）。"""
    name: str = ""
    """传给插件的配置。"""
    config: Any = None
    """是否禁用（残留但不加载）。"""
    disabled: bool = False
    """分组：config 为子条目数组。"""
    group: bool = False
    """来源记录（--dump-config 用）。"""
    origin: PatchOrigin | None = None

    def __post_init__(self) -> None:
        """校验：条目必须有 id。"""
        if not self.id:
            raise ValueError("Entry.id is required")


@dataclass
class Patch:
    """一次对条目的覆盖或插入（对应 dsh: PatchOptions）。"""

    id: str | None = None
    insert: list[Entry] | None = None
    name: str | None = None
    config: Any = None
    disabled: bool | None = None
    # 记录本次 patch 的来源（由 compose 填，便于 --dump-config 溯源）
    origin: PatchOrigin | None = None


@dataclass
class BundleSpec:
    """一个 bundle：一份 patch 文件（加上标识）。"""

    name: str
    """bundle 的 patch 文件路径。"""
    patch_path: str


@dataclass
class BootOptions:
    """启动层叠的参数（对应 spec 02-config §5）。"""

    bundles: list[BundleSpec] = field(default_factory=list)
    profile_patch: str | None = None
    home_patch: str | None = None
    overlays: list[str] = field(default_factory=list)


def clone_entry(entry: Entry) -> Entry:
    """深拷贝条目（避免多个条目共享同一个 dict config）。"""
    return copy.deepcopy(entry)
