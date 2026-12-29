"""内核基础类型别名。

对应 dsh: vendor/cordis/src/fiber.ts:74-95 (Effect) 与 registry.ts:120-133 (Plugin)。
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Iterable, Protocol, runtime_checkable

# 一个 disposer：调用即撤销此前注册的东西；可以同步也可以返回 awaitable
Disposable = Callable[[], Any]

# 对应 dsh: fiber.ts:74-95 —— effect 体的四种形态：
#   1. 同步 disposer        lambda: None
#   2. 异步 disposer        async def dispose(): ...
#   3. 同步生成器            def gen(): yield dispose1; yield dispose2
#   4. 异步生成器            async def agen(): yield dispose1
Effect = Any  # 见 events / fiber 里的具体判定


@runtime_checkable
class PluginObject(Protocol):
    """对象式插件形态：带静态元数据 + apply(ctx, config)。"""

    name: str
    Config: type[Any] | None
    inject: tuple[str, ...]

    def apply(self, ctx: Any, config: Any) -> Awaitable[None] | None:
        """对象式插件的 apply 入口。"""
        ...


@runtime_checkable
class PluginCallable(Protocol):
    """函数式插件形态。"""

    name: str | None
    Config: type[Any] | None
    inject: tuple[str, ...]

    def __call__(self, ctx: Any, config: Any) -> Awaitable[None] | None:
        """函数式插件的调用入口。"""
        ...


# 三种形态：
#   PluginFunction —— 函数（直接调用）
#   PluginClass    —— 类（实例化即 apply，__init__(ctx, config)）
#   PluginObject   —— 对象（有 .apply(ctx, config)）
Plugin = Any


def is_bailed(value: Any) -> bool:
    """对应 dsh: events.ts:13 isBailed —— 非 None/False/undefined 即 bail。

    Python 的 None 相当于 JS 的 undefined/null，False 即 False。
    """
    return value is not None and value is not False


def is_awaitable(value: Any) -> bool:
    """判断一个值是否 awaitable（coroutine / Future / Task）。"""
    import inspect

    return inspect.isawaitable(value)


def is_async_iterable(value: Any) -> bool:
    """判断是否为异步可迭代（异步生成器）。"""
    return hasattr(value, "__aiter__")


def is_iterable_effect(value: Any) -> bool:
    """判断是否为同步生成器/可迭代对象（且不是 str/bytes）。"""
    return hasattr(value, "__iter__") and not isinstance(value, (str, bytes))
