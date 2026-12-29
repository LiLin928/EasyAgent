"""Fiber —— 插件运行时实例 + effect 栈。

对应 dsh: vendor/cordis/src/fiber.ts。

Fiber 六态（dsh: fiber.ts:147）：

- ``PENDING``    已声明但依赖未满足（合法等待状态，不报错）
- ``LOADING``    apply() 执行中
- ``ACTIVE``     已加载，服务可用
- ``FAILED``     apply() 抛出或配置非法
- ``UNLOADING``  正在执行 disposer 链（此时不得再注册 effect）
- ``DISPOSED``   完全卸载

effect 栈（dsh: fiber.ts:418）：

- 注册即入栈；卸载时**逆序**执行 disposer
- 支持四种形态：同步函数、同步生成器、异步生成器、awaitable disposer
- 生成器**边产出边入栈**：中途抛错时已产出的 disposer 仍在栈上，会被正确回滚

Python 特有难点（规格 01-kernel §6.4）：
- ``ctx.effect()`` 接受同步形态（函数/同步生成器）
- ``await ctx.aeffect()`` 接受异步形态（async 函数/异步生成器）
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from .errors import CordisError

# 一个 disposer：调用即撤销；返回 None 或 awaitable（由卸载路径 await）
Disposable = Callable[[], Any]


class FiberState(str, Enum):
    """Fiber 六态。对应 dsh: fiber.ts:147 FiberState。"""

    PENDING = "pending"
    LOADING = "loading"
    ACTIVE = "active"
    FAILED = "failed"
    UNLOADING = "unloading"
    DISPOSED = "disposed"


@dataclass
class EffectMeta:
    """effect 诊断元数据。对应 dsh: fiber.ts EffectMeta。"""

    label: str
    children: list["EffectMeta"] = field(default_factory=list)


class EffectSlot:
    """一个 effect 在 fiber 栈上的位置。

    调用 ``remove()`` 立即撤销该 effect 的全部 disposer。
    （对应 dsh: fiber.ts 中 ``dispose`` 闭包的职责。）
    """

    __slots__ = ("_disposers", "meta", "registered")

    def __init__(self, meta: EffectMeta) -> None:
        """初始化 effect 槽（记录 label 的 meta）。"""
        self._disposers: list[Disposable] = []
        self.meta = meta
        self.registered = False

    def push(self, d: Disposable) -> None:
        """把一个 disposer 放入该 effect 的清单。"""
        self._disposers.append(_require_callable(d))

    def remove(self) -> None:
        """逆序执行本 effect 产出的全部 disposer。幂等。"""
        while self._disposers:
            d = self._disposers.pop()
            d()

    @property
    def count(self) -> int:
        """该 effect 的 disposer 数量。"""
        return len(self._disposers)


class Fiber:
    """插件运行时实例。

    对应 dsh: vendor/cordis/src/fiber.ts。由 ``ctx.plugin()`` 创建，
    生命周期由 Registry 与依赖可用性驱动。
    """

    def __init__(self, ctx: Any, plugin: Any = None, config: Any = None) -> None:
        """初始化 fiber 实例（PENDING，空 effect 栈）。"""
        self.ctx = ctx
        self.plugin = plugin
        self.config = config
        self.state: FiberState = FiberState.PENDING
        # 栈的元素是 EffectSlot.remove（可调用）
        self.disposables: list[Callable[[], Any]] = []
        self._effects_meta: list[EffectMeta] = []
        # 依赖的服务名（由 ctx.plugin 从 PluginSpec 填入）
        self.inject: tuple[str, ...] = ()
        # 本 fiber 提供的服务名（provide() 时登记，供依赖驱动卸载）
        self.provided: list[str] = []

    # ------------------------------------------------------------------ 状态

    def assert_active(self) -> None:
        """在注册副作用前检查状态。"""
        if self.state == FiberState.UNLOADING:
            raise CordisError("INACTIVE_EFFECT", "cannot register an effect while unloading")
        if self.state == FiberState.DISPOSED:
            raise CordisError("INACTIVE_EFFECT", "fiber is disposed")

    # ------------------------------------------------------------------ effect

    def effect(self, execute: Callable[[], Any], label: str = "anonymous") -> Callable[[], Any]:
        """同步 effect：``execute()`` 返回同步 disposer、同步生成器或 awaitable。

        对应 dsh: fiber.ts:418 ``effect()``。

        返回一个 disposer：调用它会立即撤销本 effect（逆序执行它产出的所有 disposer）。
        """
        self.assert_active()

        meta = EffectMeta(label=label)
        self._effects_meta.append(meta)
        slot = EffectSlot(meta)

        try:
            result = execute()
            self._collect(result, slot, label)
        except BaseException:
            # 执行/收集失败：已收集的 disposer 仍会执行（"部分成功也要清理"）
            slot.remove()
            self._effects_meta.pop()
            raise

        # 入栈（栈里放 slot.remove，而不是裸 disposer list）
        self.disposables.append(slot.remove)
        return slot.remove

    async def aeffect(self, execute: Callable[[], Any], label: str = "anonymous") -> Callable[[], Any]:
        """异步 effect：支持 ``async def``（→ awaitable disposer）与异步生成器。

        对应规格 01-kernel §6.4 的 ``aeffect()``。语义与 ``effect()`` 一致
        （入栈 / 逆序回滚 / 生成器边产出边入栈），只是可以 ``await`` 异步形态。
        """
        self.assert_active()

        meta = EffectMeta(label=label)
        self._effects_meta.append(meta)
        slot = EffectSlot(meta)

        try:
            result = execute()
            await self._collect_async(result, slot, label)
        except BaseException:
            slot.remove()
            self._effects_meta.pop()
            raise

        self.disposables.append(slot.remove)
        return slot.remove

    def _collect(self, result: Any, slot: EffectSlot, label: str) -> None:
        """同步形态：callable / 同步生成器。"""
        if callable(result) and not hasattr(result, "__iter__"):
            slot.push(result)
            return
        if hasattr(result, "__iter__") and not isinstance(result, (str, bytes, dict)):
            # 同步生成器：边迭代边入栈（中途抛错 → 已产出的已入栈）
            for item in result:
                slot.push(item)
            return
        raise TypeError(
            f"effect({label}): execute() must return a disposer callable or a "
            f"generator, got {type(result).__name__}"
        )

    async def _collect_async(self, result: Any, slot: EffectSlot, label: str) -> None:
        """异步形态：awaitable / 异步生成器 / 同步形态回退。"""
        if inspect.isasyncgen(result):
            async for item in result:
                slot.push(item)
            return
        if inspect.isawaitable(result):
            d = await result
            slot.push(d)
            return
        self._collect(result, slot, label)

    # ------------------------------------------------------------------ 卸载

    async def unload(self) -> None:
        """卸载：状态 → UNLOADING，逆序执行全部 disposer，状态 → DISPOSED。

        对应 dsh: fiber.ts:675 ``_unload()``。
        """
        if self.state in (FiberState.UNLOADING, FiberState.DISPOSED):
            return
        self.state = FiberState.UNLOADING
        disposers = self.disposables
        self.disposables = []
        # 逆序 —— 后注册的先撤销
        for dispose in reversed(disposers):
            result = dispose()
            if inspect.isawaitable(result):
                await result
        self._effects_meta.clear()
        self.state = FiberState.DISPOSED


def _require_callable(value: Any) -> Disposable:
    """校验一个值必须是可调用的 disposer。"""
    if not callable(value):
        raise TypeError(f"effect produced a non-callable disposer: {type(value).__name__}")
    return value
