"""先读后改：观测状态（ObservationPolicy）。

对应 dsh: packages/fs/fs-observation-policy/src/index.ts。

- 观测状态以 owner（通常 session）为键（``WeakKeyDictionary``，随 GC 回收）
- ``write_intent``：没读过 → createIfAbsent；读过且存在 → replaceIfVersion（CAS）
- ``edit_intent``：没读过 → FS_NOT_OBSERVED；读过但不存在 → FS_NOT_FOUND；存在 → CAS 版本
"""

from __future__ import annotations

from weakref import WeakKeyDictionary

from pyagent.kernel.events import event_registry

from .types import (
    Absent,
    CreateIfAbsent,
    FsEditIntent,
    FsError,
    FsObservation,
    FsTarget,
    FsWriteIntent,
    Present,
    ReplaceIfVersion,
)

# 事件注册（单决策槽：监听者不调用 next，直接返回决策）
event_registry.register("fs/read-intent", None)
event_registry.register("fs/write-intent", None)
event_registry.register("fs/edit-intent", None)
event_registry.register("fs/observed", None)


class ObservationPolicy:
    """观测状态 + 两个决策函数（对应 dsh observation policy gate）。"""

    def __init__(self) -> None:
        # owner → target_key → FsObservation
        """初始化观测状态表（owner → target_key → 观测）。"""
        self._observed: WeakKeyDictionary[object, dict[str, FsObservation]] = (
            WeakKeyDictionary())

    # ------------------------------------------------------------------ 状态

    def _owner(self, actor: object | None) -> object | None:
        # 从工具执行的 actor 推导观测状态的所有者，通常是 session
        """推导观测状态的所有者（通常是 session）。"""
        return actor

    def _get(self, owner: object | None, key: str) -> FsObservation | None:
        """读某 owner 对某 target 的观测（无则 None）。"""
        if owner is None:
            return None
        return self._observed.get(owner, {}).get(key)

    def observe(self, target: FsTarget, observation: FsObservation,
                actor: object | None) -> None:
        """记录一次观测（present/absent + version）。"""
        owner = self._owner(actor)
        if owner is None:
            return
        by_target = self._observed.setdefault(owner, {})
        by_target[target.target_key] = observation

    # ------------------------------------------------------------------ 决策

    def write_intent(self, target: FsTarget,
                     actor: object | None = None) -> FsWriteIntent:
        """写意图：没读过/确认不存在 → createIfAbsent；读过且存在 → replaceIfVersion。"""
        owner = self._owner(actor)
        prior = self._get(owner, target.target_key)
        if prior is not None and prior.kind == "present":
            return ReplaceIfVersion(version=prior.version)
        return CreateIfAbsent()

    def edit_intent(self, target: FsTarget,
                    actor: object | None = None) -> FsEditIntent:
        """编辑意图：没读过 → FS_NOT_OBSERVED；读过但不存在 → FS_NOT_FOUND。"""
        owner = self._owner(actor)
        prior = self._get(owner, target.target_key)
        if owner is None or prior is None:
            raise FsError(
                f'edit requires reading "{target.display_path}" first',
                "FS_NOT_OBSERVED",
            )
        if prior.kind == "absent":
            raise FsError(f'cannot edit "{target.display_path}": not found',
                          "FS_NOT_FOUND")
        return FsEditIntent(version=prior.version)
