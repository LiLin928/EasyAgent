"""Context —— 服务容器。

对应 dsh: vendor/cordis/src/context.ts:71（Proxy 版）。

本实现按规格 01-kernel §4 改为**显式解析 + 双通道 + .pyi 存根**：
- ``ctx.resolve("tools")`` 显式解析
- ``ctx["tools"]`` / ``ctx.tools`` 双通道（__getitem__ / __getattr__）触发同一解析

Context 是服务容器：读一个服务名即返回对应服务实例。
还有一条约定：一个 Context 归属一个 fiber —— 该 Context 上注册的全部
副作用（provide / on / effect）都记在这个 fiber 的栈上，fiber 卸载时逆序撤销。
"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Callable

from .errors import CordisError
from .events import EventsService
from .fiber import Fiber, FiberState
from .registry import RegistryService, normalize_plugin, validate_config

logger = logging.getLogger(__name__)


class Context:
    """服务容器 + 作用域根。

    对应 dsh: vendor/cordis/src/context.ts。由 ``Context.root()`` 创建根上下文，
    之后通过 ``ctx.plugin()`` 挂插件、``ctx.effect()`` 注册副作用。
    """

    def __init__(self, fiber: Fiber | None = None) -> None:
        # 每个 Context 都归属一个 fiber（default: 新建一个根 fiber）
        """初始化上下文（服务表 / 事件 / 注册表 / 元数据）。"""
        self.fiber: Fiber = fiber if fiber is not None else Fiber(self)

        self._services: dict[str, Any] = {}
        # 根上下文单例：所有 ``extend`` 共享同一个 registry / events 实例
        # 以便：on() 的监听者对全局可见；registry 知道全部 fiber
        self._events: EventsService = EventsService(self)
        self._registry: RegistryService = RegistryService(self)
        self._root: Context = self
        self._meta: dict[str, Any] = {}
        self._scope_key: Any = None

    # ------------------------------------------------------------------ 构造

    @classmethod
    def root(cls) -> "Context":
        """创建根上下文（空配置）。"""
        ctx = cls()
        ctx.fiber.state = FiberState.ACTIVE
        return ctx

    # ------------------------------------------------------------------ 子上下文

    def extend(self, meta: dict[str, Any] | None = None) -> "Context":
        """子上下文：共享同一服务表 / registry / events，但拥有自己的 meta。

        对应 dsh: context.ts ``extend(meta)`` —— 原型继承当前上下文。
        """
        child = Context.__new__(Context)
        child.fiber = self.fiber
        child._services = self._services
        child._events = self._events
        child._registry = self._registry
        child._root = self._root
        child._meta = {**self._meta, **(meta or {})}
        child._scope_key = getattr(self, "_scope_key", None)
        return child

    def scoped(self, key: Any) -> "Context":
        """作用域化上下文：记录 scope key。

        对应 dsh: packages/core/scope ``createScope(ctx, key)``。
        scope 内注册的副作用（provide / on / effect）挂在**本 scope 自己的
        fiber** 上，随该 scope 的 dispose 回卷；所以不同 scope 的注册互不可见。

        本实现只有单层作用域（不做多级继承 / isolate realm）。
        """
        from .fiber import Fiber as _Fiber  # 局部避免循环导入

        scope_ctx = Context.__new__(Context)
        scope_ctx.fiber = _Fiber(self._root, None, None)
        scope_ctx.fiber.state = FiberState.ACTIVE
        scope_ctx._services = self._services      # 服务表全局共享
        scope_ctx._events = self._events
        scope_ctx._registry = self._registry
        scope_ctx._root = self._root
        scope_ctx._meta = dict(self._meta)
        scope_ctx._scope_key = key
        return scope_ctx

    # ------------------------------------------------------------------ 服务访问（双通道）

    # 事件转发（必须显式定义，否则 __getattr__ 会把它当服务名解析）
    def on(self, name: str, listener: Any, *, prepend: bool = False) -> Any:
        """注册监听者；返回 disposer。对应 dsh: events.ts:270 ``on()``。"""
        return self._events.on(name, listener, prepend=prepend, ctx=self)

    def once(self, name: str, listener: Any, *, prepend: bool = False) -> Any:
        """只触发一次的监听者。对应 dsh: events.ts:289 ``once()``。"""
        return self._events.once(name, listener, prepend=prepend, ctx=self)

    def emit(self, name: str, *args: Any) -> None:
        """同步派发。对应 dsh: events.ts:194 ``emit``。"""
        self._events.emit(name, *args)

    async def parallel(self, name: str, *args: Any) -> None:
        """并发派发。对应 dsh: events.ts:183 ``parallel``。"""
        await self._events.parallel(name, *args)

    async def serial(self, name: str, *args: Any) -> Any:
        """顺序派发，遇 bail 即返回。对应 dsh: events.ts:204 ``serial``。"""
        return await self._events.serial(name, *args)

    def bail(self, name: str, *args: Any) -> Any:
        """同步短路派发。对应 dsh: events.ts:217 ``bail``。"""
        return self._events.bail(name, *args)

    async def waterfall(self, name: str, *args: Any,
                        default: Callable[[], Any] | None = None) -> Any:
        """环绕中间件派发。对应 dsh: events.ts:234 ``waterfall``。"""
        return await self._events.waterfall(name, *args, default=default)

    def __getitem__(self, name: str) -> Any:
        """按服务名取服务（ctx['tools']）。"""
        return self._resolve(name)

    def __getattr__(self, name: str) -> Any:
        # 只对非 dunder 属性走服务解析（避免 copy/pickle 等协议干扰）
        """按属性名解析服务（ctx.tools）；dunder 与下划线名不走解析。"""
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        # 内部属性不走解析（如 _services/_events 等在正常属性查找中已命中，
        # 这里只处理 __getattr__ 兜底的未命中）
        if name.startswith("_"):
            raise AttributeError(name)
        return self._resolve(name)

    # 这些名字是 Context 的内置属性（显式属性），不走服务解析
    events: EventsService  # 见 property 替代

    @property
    def events(self) -> EventsService:  # type: ignore[override]
        """事件服务（转发到共享 EventsService 的句柄）。"""
        return self._events

    @property
    def registry(self) -> RegistryService:  # type: ignore[override]
        """插件注册表。"""
        return self._registry

    # ------------------------------------------------------------------ 解析

    def _resolve(self, name: str) -> Any:
        """解析服务；缺失抛 ``ServiceNotFoundError``；提供者未满足抛 ``ServiceUnavailableError``。

        若当前是 scoped context（``_scope_key`` 非空）且服务实现 ``scoped_view``，
        返回绑定该 scope 的视图（dsh: 服务经 ctx 代理带上调用作用域）。
        """
        if name in self._services:
            svc = self._services[name]
            if self._scope_key is not None and hasattr(svc, "scoped_view"):
                return svc.scoped_view(self._scope_key, self)
            return svc

        # 检查全局 registry 是否有"已注册但依赖未满足"的提供者
        waiters = self._registry._waiters.get(name) if hasattr(self._registry, "_waiters") else None
        if waiters:
            pending = [f for f in waiters if f.state == FiberState.PENDING]
            if pending:
                raise CordisError(
                    "SERVICE_UNAVAILABLE",
                    f'service "{name}" has providers waiting on dependencies: '
                    + ", ".join(f"{getattr(f.plugin, '__name__', f.plugin)!r}" for f in pending),
                )
        raise CordisError("SERVICE_NOT_FOUND", f'service "{name}" is not provided')

    def resolve(self, name: str) -> Any:
        """显式解析服务。"""
        return self._resolve(name)

    def try_resolve(self, name: str) -> Any | None:
        """解析可选服务：不存在返回 None。"""
        if name in self._services:
            svc = self._services[name]
            if self._scope_key is not None and hasattr(svc, "scoped_view"):
                return svc.scoped_view(self._scope_key, self)
            return svc
        return None

    def has_service(self, name: str) -> bool:
        """服务是否已提供。"""
        return name in self._services

    # ------------------------------------------------------------------ 副作用

    @property
    def effect(self) -> Callable[[Callable[[], Any], str], Callable[[], Any]]:
        # 提供给外部以 ``ctx.effect(...)`` 形式调用；实际委托 fiber.effect
        """注册一条 effect（ctx.effect(fn, label) 可用）。"""
        return _EffectCallable(self.fiber, self)

    async def aeffect(self, execute: Callable[[], Any], label: str = "anonymous") -> Callable[[], Any]:
        """异步 effect（async 函数 / 异步生成器）；对应规格 01-kernel §6.4。"""
        return await self.fiber.aeffect(execute, label)

    def provide(self, name: str, value: Any) -> Callable[[], Any]:
        """注册服务。注册即 effect（随所属 fiber 卸载自动注销）。

        对应 dsh: context.ts ``provide()`` + service.ts 构造即注册。

        重复提供同名服务 → 抛 ``DUPLICATE_SERVICE``（补偿 dsh 的反射表）。
        """
        if name in self._services and self._services[name] is not value:
            raise CordisError("DUPLICATE_SERVICE", f'service "{name}" is already provided')

        def execute() -> Callable[[], None]:
            """execute：注册服务并返回注销 disposer。"""
            self._services[name] = value
            # 记到当前 fiber 的 provided 列表（供依赖驱动卸载）
            if name not in self.fiber.provided:
                self.fiber.provided.append(name)

            def dispose() -> None:
                """dispose：注销服务并通知等待者。"""
                if self._services.get(name) is value:
                    self._services.pop(name, None)
                try:
                    self.fiber.provided.remove(name)
                except ValueError:
                    pass
                # 通知等待者：服务消失
                self._notify_unprovided(name)

            return dispose

        dispose = self.fiber.effect(execute, f"provide({name})")
        # 通知等待者：服务出现
        self._notify_provided(name)
        return dispose

    def provide_effect(self, name: str, value: Any) -> Callable[[], Any]:
        """同 provide() 的别名（便于读代码时与 dsh 的 provide 对应）。"""
        return self.provide(name, value)

    def _notify_provided(self, name: str) -> None:
        """服务可用 → 唤醒等待它的 fiber（依赖驱动）。"""
        waiters = self._registry._waiters.get(name)
        if not waiters:
            return
        for fiber in list(waiters):
            if self._deps_satisfied(fiber):
                waiters.discard(fiber)
                self._schedule_load(fiber)

    def _notify_unprovided(self, name: str) -> None:
        """服务注销 → 依赖它的 ACTIVE fiber 回到 PENDING 并卸载。"""
        for fiber in list(self._registry.all()):
            if fiber.state == FiberState.ACTIVE and name in getattr(fiber, "inject", ()):
                self._schedule_unload(fiber)

    def _deps_satisfied(self, fiber: Fiber) -> bool:
        """检查 fiber 需要的依赖服务是否全部可用。"""
        return all(dep in self._services for dep in getattr(fiber, "inject", ()))

    def _schedule_load(self, fiber: Fiber) -> Any:
        """触发 fiber 加载（依赖满足时）。有事件循环走异步，否则同步加载。"""
        import asyncio

        if fiber.state in (FiberState.ACTIVE, FiberState.LOADING):
            return None
        if not self._deps_satisfied(fiber):
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 无事件循环 —— 同步加载（便于测试与纯同步用法）
            self._activate_pending_fiber(fiber)
            return None
        return loop.create_task(self._load_fiber(fiber))

    def _schedule_unload(self, fiber: Fiber) -> Any:
        """调度一个 fiber 的卸载（有事件循环时用 task）。"""
        import asyncio

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return loop.create_task(self._unload_fiber(fiber))

    def _activate_pending_fiber(self, fiber: Fiber) -> None:
        """把 PENDING 的 fiber 按当前依赖状态激活（同步）。"""
        plugin = fiber.plugin
        spec = normalize_plugin(plugin)
        validated = validate_config(spec, fiber.config)
        self._activate_fiber(fiber, spec, validated)

    async def _load_fiber(self, fiber: Fiber) -> None:
        """加载一个 fiber：apply 并置 ACTIVE（含异步 apply）。"""
        if fiber.state in (FiberState.ACTIVE, FiberState.LOADING):
            return
        if not self._deps_satisfied(fiber):
            return
        plugin = fiber.plugin
        spec = normalize_plugin(plugin)
        validated = validate_config(spec, fiber.config)
        fiber.state = FiberState.LOADING
        plugin_ctx = self._fork_for_fiber(fiber)
        try:
            result = spec.apply(plugin_ctx, validated)
        except BaseException:
            fiber.state = FiberState.FAILED
            raise
        if inspect.isawaitable(result):
            await result
        fiber.state = FiberState.ACTIVE
        self._notify_loaded(fiber)

    # ------------------------------------------------------------------ 插件

    def plugin(self, p: Any, config: Any = None) -> Fiber:
        """挂载插件，返回 Fiber。

        对应 dsh: context.ts ``plugin(p, config)`` / registry.ts ``new Fiber``。

        流程（规格 01-kernel §6.2）：
        1. 规范化插件形态、校验 config → 非法则 FAILED 并抛 ValidationError
        2. 检查 inject 依赖 → 不满足则 PENDING（合法等待，不报错）
        3. 满足 → LOADING → apply(ctx, config) → ACTIVE / FAILED
        """
        spec = normalize_plugin(p)

        # 规范化配置（可能抛 ValidationError）
        try:
            validated = validate_config(spec, config)
        except Exception as exc:
            fiber = Fiber(self, p, config)
            fiber.inject = spec.inject
            fiber.state = FiberState.FAILED
            self._registry.register_fiber(fiber)
            raise exc

        # 新建 fiber：它拥有一个自己的扩展 context（其上的 effect 归该 fiber）
        fiber = Fiber(self, p, config)
        fiber.inject = spec.inject
        fiber.state = FiberState.PENDING
        self._registry.register_fiber(fiber)

        # 检查依赖
        if not all(dep in self._services for dep in spec.inject):
            for dep in spec.inject:
                if dep not in self._services:
                    self._registry._waiters.setdefault(dep, set()).add(fiber)
            return fiber

        # 满足 → 立即加载（同步路径；apply 可以是 async）
        self._activate_fiber(fiber, spec, validated)
        return fiber

    def _activate_fiber(self, fiber: Fiber, spec: Any, validated: Any) -> None:
        """执行 apply 并置状态。若 apply 返回 awaitable 则交由事件循环完成。"""
        fiber.state = FiberState.LOADING
        # 把插件上下文设为该 fiber 专属的 extend（effect 归它）
        plugin_ctx = self._fork_for_fiber(fiber)
        try:
            result = spec.apply(plugin_ctx, validated)
        except BaseException:
            fiber.state = FiberState.FAILED
            raise

        if inspect.isawaitable(result):
            import asyncio

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                raise RuntimeError(
                    "plugin apply() returned an awaitable but no event loop is running"
                )
            loop.create_task(self._finish_async_apply(fiber, result))
        else:
            fiber.state = FiberState.ACTIVE
            self._notify_loaded(fiber)

    async def _finish_async_apply(self, fiber: Fiber, result: Any) -> None:
        """等待异步 apply 完成并置状态（失败则回滚）。"""
        try:
            await result
        except BaseException:
            fiber.state = FiberState.FAILED
            # 回滚已注册 effect
            await fiber.unload()
            raise
        fiber.state = FiberState.ACTIVE
        self._notify_loaded(fiber)

    def _fork_for_fiber(self, fiber: Fiber) -> "Context":
        """为 fiber 创建子 Context：服务表共享，但 effect 归该 fiber。"""
        child = Context.__new__(Context)
        child.fiber = fiber
        child._services = self._services
        child._events = self._events
        child._registry = self._registry
        child._root = self._root
        child._meta = dict(self._meta)
        child._scope_key = getattr(self, "_scope_key", None)
        return child

    def _notify_loaded(self, fiber: Fiber) -> None:
        """广播 internal/plugin-loaded。"""
        self._events.emit("internal/plugin-loaded", fiber)

    def _notify_unloaded(self, fiber: Fiber) -> None:
        """广播 internal/plugin-unloaded。"""
        self._events.emit("internal/plugin-unloaded", fiber)

    # ------------------------------------------------------------------ 卸载

    async def _unload_fiber(self, fiber: Fiber) -> None:
        """依赖消失导致的卸载：撤销 effect 栈，然后把 fiber 置回 PENDING。

        与 ``fiber.unload()``（终态 DISPOSED）不同：这是"依赖驱动"的暂停 ——
        依赖回来时同一个 fiber 会被重新激活。
        """
        if fiber.state in (FiberState.PENDING, FiberState.DISPOSED):
            return
        # 先把状态置为 UNLOADING，逆序撤销全部 effect（disposer 可能检查状态）
        fiber.state = FiberState.UNLOADING
        disposers = list(fiber.disposables)
        fiber.disposables.clear()
        for dispose in reversed(disposers):
            result = dispose()
            if inspect.isawaitable(result):
                await result
        fiber._effects_meta.clear()
        fiber.provided.clear()
        self._notify_unloaded(fiber)
        # 依赖消失 → 回到 PENDING（等待依赖回来）
        fiber.state = FiberState.PENDING
        # 重新登记等待者（等它缺的依赖）
        for dep in fiber.inject:
            if dep not in self._services:
                self._registry._waiters.setdefault(dep, set()).add(fiber)

    # ------------------------------------------------------------------ inject 语法糖

    def inject(self, deps: tuple[str, ...],
               callback: Callable[["Context"], Any]) -> Fiber:
        """``ctx.inject(deps, cb)`` 语法糖 —— 等价于 plugin({inject, apply})。"""

        class _InjectPlugin:
            name = "inject"
            inject = tuple(deps)

            def apply(self, ctx: Context) -> Any:
                """语法糖插件的 apply：直接调回调。"""
                return callback(ctx)

        return self.plugin(_InjectPlugin(), None)

    # ------------------------------------------------------------------ 内部辅助

    def _schedule_load_for(self, fiber: Fiber) -> Any:
        """对给定 fiber 调度加载（内部便利方法）。"""
        return self._schedule_load(fiber)


class _EffectCallable:
    """让 ``ctx.effect(execute, label)`` 以函数形态调用（同时仍能等待 aeffect）。"""

    __slots__ = ("_fiber", "_ctx")

    def __init__(self, fiber: Fiber, ctx: Context) -> None:
        """构造可调用的 effect 入口。"""
        self._fiber = fiber
        self._ctx = ctx

    def __call__(self, execute: Callable[[], Any], label: str = "anonymous") -> Callable[[], Any]:
        """委托给 fiber.effect 注册副作用。"""
        return self._fiber.effect(execute, label)


# 确保 ``Context.effect`` 既能被当函数用，也能被当属性访问：
# 上面把 effect 定义成 property 返回 _EffectCallable，从而 ``ctx.effect(fn)`` 可用。
