"""事件系统：EventRegistry + 五种派发模式。

对应 dsh: vendor/cordis/src/events.ts:32 (DispatchMode), :183/:204/:217/:234 (五模式)。

设计要点（逐条对照 dsh 源码）：

- ``emit``      同步调用所有监听者，不等待返回值
- ``parallel``  ``asyncio.gather(return_exceptions=True)``，全部完成，错误聚合成 ``ExceptionGroup``
- ``serial``    顺序 ``await``，遇到 bail 值（非 None 且非 False）即返回
- ``bail``      同步，遇到第一个 bail 值即返回
- ``waterfall`` 环绕中间件：每个监听者收到 ``(args..., next)``，不调 ``next()`` 即否决

Python 相对 TS 的差异：
- 没有 TypeScript 声明合并 —— 用运行期 ``EventRegistry`` 注册事件类型
- ``AggregateError`` → Python 3.11 的 ``ExceptionGroup``
- ``AsyncIterable`` 监听者回调返回值可能是 awaitable —— 统一 ``await``
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 监听者：可以为同步函数，也可以为 async 函数
Listener = Callable[..., Any]


class EventRegistry:
    """事件类型注册表 —— 替代 TypeScript 的 ``declare module`` 声明合并。

    各模块在 import 时注册自己关心的事件名与 payload 类型；
    ``ctx.on()`` 对未注册的事件名发 warning（不拒绝，只提示）。
    """

    def __init__(self) -> None:
        """初始化事件类型注册表（事件名 → payload 类型）。"""
        self._types: dict[str, type[Any] | None] = {}

    def register(self, name: str, payload: type[Any] | None = None) -> None:
        """注册一个事件名及其 payload 类型（可为 None 表示无类型）。"""
        self._types[name] = payload

    def is_known(self, name: str) -> bool:
        """事件名是否已注册。"""
        return name in self._types

    def payload_type(self, name: str) -> type[Any] | None:
        """取事件 payload 类型（未注册返回 None）。"""
        return self._types.get(name)

    def names(self) -> frozenset[str]:
        """全部已注册事件名。"""
        return frozenset(self._types)


# 全局默认事件注册表（模块 import 时往这里注册）
event_registry = EventRegistry()


class EventsService:
    """事件派发服务（挂在 ``Context.events`` 上）。

    监听者按注册顺序保存；``prepend=True`` 插到最前。
    监听者用 ``name`` 隔离（每个事件名一个列表）。
    """

    def __init__(self, ctx: Any) -> None:
        """初始化事件服务（事件名 → 监听者列表）。"""
        self._ctx = ctx
        self._hooks: dict[str, list[Listener]] = {}

    # ------------------------------------------------------------------ 注册

    def on(self, name: str, listener: Listener, *, prepend: bool = False,
           ctx: Any = None) -> Any:
        """注册监听者；返回 disposer。对应 dsh: events.ts:270 ``on()``。

        监听者随**调用方**的 fiber 卸载自动撤销（内部就是一条 effect）。
        ``ctx`` 省略时用服务创建时的 ctx（一般只用在根上）。
        """
        if not event_registry.is_known(name):
            logger.warning("ctx.on(%r): event name is not registered in EventRegistry", name)

        owner = ctx if ctx is not None else self._ctx
        hooks = self._hooks.setdefault(name, [])
        label = f"ctx.on({name!r})"

        def execute() -> Callable[[], None]:
            """execute：按 prepend 插入监听者并返回注销 disposer。"""
            if prepend:
                hooks.insert(0, listener)
            else:
                hooks.append(listener)

            def dispose() -> None:
                # 直接按身份移除：若同一 listener 被注册多次，只移除本次那一个
                """dispose：注销监听者。"""
                for i, item in enumerate(hooks):
                    if item is listener:
                        del hooks[i]
                        break

            return dispose

        return owner.fiber.effect(execute, label)

    def once(self, name: str, listener: Listener, *, prepend: bool = False,
             ctx: Any = None) -> Any:
        """只触发一次的监听者。对应 dsh: events.ts:289 ``once()``。"""
        dispose_box: list[Any] = []

        def wrapper(*args: Any) -> Any:
            """一次性监听者的包装：首次调用后先注销再执行。"""
            if dispose_box:
                dispose_box[0]()
            return listener(*args)

        dispose = self.on(name, wrapper, prepend=prepend, ctx=ctx)
        dispose_box.append(dispose)
        return dispose

    def listeners_of(self, name: str) -> list[Listener]:
        """取某事件名的监听者列表（拷贝，避免派发时被修改）。"""
        return list(self._hooks.get(name, ()))

    def listener_count(self, name: str) -> int:
        """某事件名的监听者数量。"""
        return len(self._hooks.get(name, ()))

    # ------------------------------------------------------------------ 派发

    def emit(self, name: str, *args: Any) -> None:
        """同步调用所有监听者，不等待返回值。

        对应 dsh: events.ts:194 ``emit``。
        """
        for cb in self.listeners_of(name):
            cb(*args)

    async def parallel(self, name: str, *args: Any) -> None:
        """并发运行所有监听者，全部完成后返回；错误聚合成 ExceptionGroup。

        对应 dsh: events.ts:183 ``parallel``。
        """
        listeners = self.listeners_of(name)
        if not listeners:
            return
        results = await asyncio.gather(
            *(self._invoke(cb, args) for cb in listeners),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            raise ExceptionGroup(f"parallel dispatch {name!r} failed", errors)

    async def serial(self, name: str, *args: Any) -> Any:
        """顺序 await，遇到 bail 值即返回该值。

        对应 dsh: events.ts:204 ``serial``。
        """
        for cb in self.listeners_of(name):
            result = await self._invoke(cb, args)
            if _is_bailed(result):
                return result
        return None

    def bail(self, name: str, *args: Any) -> Any:
        """同步，遇到第一个 bail 值即返回。对应 dsh: events.ts:217 ``bail``。"""
        for cb in self.listeners_of(name):
            result = cb(*args)
            if _is_bailed(result):
                return result
        return None

    async def waterfall(self, name: str, *args: Any,
                        default: Callable[[], Any] | None = None) -> Any:
        """环绕中间件：监听者收到 ``(*args, next)``，不调 next 即否决。

        对应 dsh: events.ts:234 ``waterfall``。

        - 监听者按注册顺序从外到内依次运行
        - 最后一个监听者调用的 ``next()`` 调用 ``default``（终末 continuation）
        - 监听者可以是同步函数或 async 函数；其返回值可以是普通值或 awaitable
        - 不调用 next() 的监听者即短路整条链（否决）
        """
        listeners = self.listeners_of(name)
        index = -1

        async def nxt() -> Any:
            """waterfall 的 next 链：依次调用监听者，最后调用 default。"""
            nonlocal index
            index += 1
            if index < len(listeners):
                cb = listeners[index]
                result = cb(*args, nxt)
                if inspect.isawaitable(result):
                    result = await result
                return result
            if default is not None:
                result = default()
                if inspect.isawaitable(result):
                    result = await result
                return result
            return None

        return await nxt()

    # ------------------------------------------------------------------ 内部

    @staticmethod
    async def _invoke(cb: Listener, args: tuple[Any, ...]) -> Any:
        """异步调用一个监听者（兼容同步/异步返回值）。"""
        result = cb(*args)
        if inspect.isawaitable(result):
            result = await result
        return result


def _is_bailed(value: Any) -> bool:
    """对应 dsh: events.ts:13 ``isBailed``：非 None 且非 False 即 bail。"""
    return value is not None and value is not False
