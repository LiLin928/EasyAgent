"""patch 应用算法。

对应 dsh: ``vendor/include/src/index.ts:59-133 applyEntryPatches``。

四条语义（规格 02-config §4.1）：
1. **整块替换 config**（不合并）：patch 给了 config → ``target.config = deepcopy(patch.config)``
2. **insert 后立即建索引**：同层后续 patch 才能命中刚插入的条目
3. **name 断言**：``id`` 命中但 ``name`` 不匹配 → warn 并跳过，不误改
4. **patch 目标不存在 → warn 不失败**（对齐 dsh：升级后旧 patch 允许失效）
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from .types import Entry, Patch


def warn_collector() -> tuple[list[str], Callable[[str], None]]:
    """返回 (收集列表, warn 函数) —— 测试用。"""
    warnings: list[str] = []

    def warn(msg: str) -> None:
        """收集警告的 warn 回调。"""
        warnings.append(msg)

    return warnings, warn


def apply_patches(
    entries: list[Entry],
    patches: list[Patch],
    warn: Callable[[str], None] | None = None,
) -> list[Entry]:
    """把有序 patch 列表应用到条目列表上，返回新条目树。"""
    if warn is None:
        warn = lambda _msg: None  # noqa: E731

    # 深拷贝：保证 patch 列表可重复应用、可回退
    data: list[Entry] = copy.deepcopy(entries)
    if not patches:
        return data

    # 建索引：递归进 group 的子条目
    index: dict[str, Entry] = {}

    def build_index(lst: list[Entry]) -> None:
        """为条目树建 id → Entry 索引（递归进 group）。"""
        for e in lst:
            if e.id:
                index[e.id] = e
            if e.group and isinstance(e.config, list):
                build_index(e.config)

    build_index(data)

    for patch in patches:
        # ---- case 1: insert ----
        if patch.insert is not None:
            # 先深拷贝一次，data 与 index 用同一批对象（避免"影子对象"）
            copied_insert = copy.deepcopy(patch.insert)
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
                target.config.extend(copied_insert)
            else:
                data.extend(copied_insert)
            # 关键：为本层刚插入的行建索引（同层后续 patch 才能命中）
            build_index(copied_insert)
            continue

        # ---- case 2: 非 insert 必须带 id ----
        if not patch.id:
            warn("patch: id is required for non-insert patches")
            continue

        # ---- case 3: 按 id 定位（支持 group 内子条目直接定位）----
        target = find_by_id(data, patch.id)
        if target is None:
            warn(f'patch: entry "{patch.id}" not found')
            continue
        if patch.name and target.name != patch.name:
            warn(
                f'patch: entry "{patch.id}" has name "{target.name}", '
                f'expected "{patch.name}", skipping'
            )
            continue

        # ---- case 4: 整块替换 config（不合并）----
        if patch.config is not None:
            target.config = copy.deepcopy(patch.config)
        if patch.disabled is not None:
            target.disabled = patch.disabled
        if patch.origin is not None:
            target.origin = patch.origin

    return data


def find_by_id(entries: list[Entry], entry_id: str) -> Entry | None:
    """在条目树（含 group 的子条目）里找 id。"""
    for e in entries:
        if e.id == entry_id:
            return e
        if e.group and isinstance(e.config, list):
            found = find_by_id(e.config, entry_id)
            if found is not None:
                return found
    return None


def index_entries(entries: list[Entry]) -> dict[str, Entry]:
    """建全量 id → Entry 索引（含 group 内）。"""
    index: dict[str, Entry] = {}

    def walk(lst: list[Entry]) -> None:
        """递归遍历条目树建 id → Entry 索引。"""
        for e in lst:
            if e.id:
                index[e.id] = e
            if e.group and isinstance(e.config, list):
                walk(e.config)

    walk(entries)
    return index


def check_duplicate_ids(entries: list[Entry], warn: Callable[[str], None]) -> None:
    """检查重复 id（规格 §9：重复 id 是失败条件）。

    注意：patch 应用的中间态可能临时重名（insert 后 patch 覆盖不改变 id）；
    这里在**最终条目树**上做检查。
    """
    seen: set[str] = set()
    dups: set[str] = set()

    def walk(lst: list[Entry]) -> None:
        """递归遍历条目树收集重复 id。"""
        for e in lst:
            if e.id in seen:
                dups.add(e.id)
            seen.add(e.id)
            if e.group and isinstance(e.config, list):
                walk(e.config)

    walk(entries)
    for d in sorted(dups):
        warn(f'duplicate entry id "{d}"')
    if dups:
        raise ValueError("duplicate entry ids: " + ", ".join(sorted(dups)))
