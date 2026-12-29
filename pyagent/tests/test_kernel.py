"""M1 内核验收测试。

对应 specs/01-kernel.md §12 验收标准 7 条 + 边界情形。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from pyagent.kernel import Context, CordisError, Fiber, FiberState, Service, ValidationError


# ---------------------------------------------------------------------------
# 1. 挂载：函数 / 类 / 对象 三种形态插件都能挂载
# ---------------------------------------------------------------------------

def test_mount_function_plugin():
    ctx = Context.root()
    calls: list[str] = []

    def fn(ctx_):  # noqa: ANN001
        calls.append("fn")
        ctx_.provide("svc_fn", "ok")

    fiber = ctx.plugin(fn)
    assert fiber.state is FiberState.ACTIVE
    assert calls == ["fn"]
    assert ctx["svc_fn"] == "ok"
    assert ctx.svc_fn == "ok"


def test_mount_class_plugin():
    ctx = Context.root()
    calls: list[str] = []

    class MyPlugin:
        name = "cls"

        def __init__(self, ctx_, config):  # noqa: ANN001
            calls.append("cls")
            ctx_.provide("svc_cls", "ok")

    fiber = ctx.plugin(MyPlugin)
    assert fiber.state is FiberState.ACTIVE
    assert calls == ["cls"]
    assert ctx.svc_cls == "ok"


def test_mount_object_plugin():
    ctx = Context.root()
    calls: list[str] = []

    class ObjPlugin:
        name = "obj"

        def apply(self, ctx_, config):  # noqa: ANN001
            calls.append("obj")
            ctx_.provide("svc_obj", "ok")

    fiber = ctx.plugin(ObjPlugin())
    assert fiber.state is FiberState.ACTIVE
    assert calls == ["obj"]
    assert ctx.svc_obj == "ok"


async def test_mount_async_function_plugin():
    ctx = Context.root()

    async def afn(ctx_):  # noqa: ANN001
        ctx_.provide("svc_async", 42)

    fiber = ctx.plugin(afn)
    assert fiber.state is FiberState.LOADING
    # 事件循环里跑完异步 apply
    await _drain()
    assert fiber.state is FiberState.ACTIVE
    assert ctx.svc_async == 42


async def _drain() -> None:
    """让当前事件循环里挂起的任务跑完。"""
    await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# 2. 依赖驱动：删掉 provider，consumer 变 pending 且不报错；provider 回来自动重载
# ---------------------------------------------------------------------------

def test_dependent_plugin_pending_without_provider_and_reloads():
    ctx = Context.root()
    log: list[str] = []

    class Consumer:
        name = "consumer"
        inject = ("tools",)

        def apply(self, ctx_, config):  # noqa: ANN001
            log.append("consumer-loaded")
            ctx_.provide("consumer_svc", True)

    consumer = ctx.plugin(Consumer())
    # 依赖缺失 → 合法等待状态，不是错误
    assert consumer.state is FiberState.PENDING
    assert log == []

    # Provider 来了 → 消费方自动加载
    class Provider:
        name = "provider"

        def apply(self, ctx_, config):  # noqa: ANN001
            ctx_.provide("tools", object())

    provider = ctx.plugin(Provider())
    assert provider.state is FiberState.ACTIVE
    assert consumer.state is FiberState.ACTIVE
    assert log == ["consumer-loaded"]


async def test_provider_unload_pends_consumer():
    ctx = Context.root()
    log: list[str] = []

    class Provider:
        name = "provider"

        def apply(self, ctx_, config):  # noqa: ANN001
            ctx_.provide("tools", object())

    class Consumer:
        name = "consumer"
        inject = ("tools",)

        def apply(self, ctx_, config):  # noqa: ANN001
            log.append("loaded")

    ctx.plugin(Provider())
    consumer = ctx.plugin(Consumer())
    assert consumer.state is FiberState.ACTIVE

    # 删除 provider 服务（其 effect 被撤销）→ 依赖它的 consumer 应卸载并回到 PENDING
    ctx._services.pop("tools", None)
    ctx._notify_unprovided("tools")
    await _drain()  # 让调度任务跑完
    assert consumer.state is FiberState.PENDING


async def test_consumer_reloads_when_provider_returns():
    """依赖驱动的完整闭环：依赖消失 → PENDING；依赖回来 → 自动重新加载。"""
    ctx = Context.root()
    log: list[str] = []

    class Provider:
        name = "provider"

        def apply(self, ctx_, config):  # noqa: ANN001
            ctx_.provide("tools", object())

    class Consumer:
        name = "consumer"
        inject = ("tools",)

        def apply(self, ctx_, config):  # noqa: ANN001
            log.append("loaded")
            ctx_.provide("consumer_svc", True)

    ctx.plugin(Provider())
    consumer = ctx.plugin(Consumer())
    assert consumer.state is FiberState.ACTIVE
    assert log == ["loaded"]

    # 依赖消失 → 卸载回 PENDING
    ctx._services.pop("tools", None)
    ctx._notify_unprovided("tools")
    await _drain()
    assert consumer.state is FiberState.PENDING

    # 依赖回来 → 同一个 fiber 自动重新加载
    ctx.provide("tools", object())
    await _drain()
    assert consumer.state is FiberState.ACTIVE
    assert log == ["loaded", "loaded"]


# ---------------------------------------------------------------------------
# 3. 逆序回滚：注册 A→B→C，卸载后 disposer 执行顺序为 C→B→A
# ---------------------------------------------------------------------------

def test_reverse_order_dispose():
    ctx = Context.root()
    order: list[str] = []

    def make(name: str):
        def execute():
            order.append(f"up-{name}")

            def dispose():
                order.append(f"down-{name}")

            return dispose

        return execute

    ctx.effect(make("A"))
    ctx.effect(make("B"))
    ctx.effect(make("C"))
    assert order == ["up-A", "up-B", "up-C"]

    # 模拟 fiber 卸载
    asyncio.run(ctx.fiber.unload())
    assert order == ["up-A", "up-B", "up-C", "down-C", "down-B", "down-A"]


# ---------------------------------------------------------------------------
# 4. 卸载中注册：UNLOADING 状态下注册 effect 抛 INACTIVE_EFFECT
# ---------------------------------------------------------------------------

def test_effect_during_unloading_raises_inactive_effect():
    ctx = Context.root()
    ctx.fiber.state = FiberState.UNLOADING

    with pytest.raises(CordisError) as exc:
        ctx.effect(lambda: None)

    assert exc.value.code == "INACTIVE_EFFECT"


# ---------------------------------------------------------------------------
# 5. 生成器 effect：yield 形态中途抛错，已产出的 disposer 仍回滚
# ---------------------------------------------------------------------------

def test_sync_generator_effect_partial_failure_still_rolls_back():
    ctx = Context.root()
    disposed: list[str] = []

    def execute():
        def d1():
            disposed.append("d1")

        def d2():
            disposed.append("d2")

        def gen():
            yield d1
            yield d2
            # 生成器中途抛错（第三种形态里出问题）
            raise RuntimeError("boom-mid-generator")

        return gen()

    with pytest.raises(RuntimeError, match="boom-mid-generator"):
        ctx.effect(execute)

    # 已产出的 d1、d2 都被回滚（逆序 d2 → d1）
    assert disposed == ["d2", "d1"]


async def test_async_generator_effect_partial_failure_still_rolls_back():
    ctx = Context.root()
    disposed: list[str] = []

    def execute():
        async def agen():
            yield lambda: disposed.append("d1")
            yield lambda: disposed.append("d2")
            raise RuntimeError("boom-async")

        return agen()

    with pytest.raises(RuntimeError, match="boom-async"):
        await ctx.aeffect(execute)

    assert disposed == ["d2", "d1"]


# ---------------------------------------------------------------------------
# 6. 五模式：emit / parallel / serial / bail / waterfall
# ---------------------------------------------------------------------------

def test_emit_calls_all_listeners_not_awaiting():
    ctx = Context.root()
    seen: list[int] = []

    ctx.on("demo", lambda v: seen.append(v))
    ctx.on("demo", lambda v: seen.append(v * 10))
    ctx.emit("demo", 1)
    assert seen == [1, 10]


def test_emit_ignores_return_values():
    ctx = Context.root()

    def listener(v):
        return "ignored"

    ctx.on("demo", listener)
    result = ctx.events.emit("demo", 1)  # type: ignore[misc]
    assert result is None


def test_parallel_runs_all_and_aggregates_errors():
    ctx = Context.root()
    ran: list[str] = []

    async def good(_):
        ran.append("good")

    async def bad(_):
        ran.append("bad")
        raise ValueError("boom")

    ctx.on("demo", good)
    ctx.on("demo", bad)

    with pytest.raises(ExceptionGroup) as exc:
        asyncio.run(ctx.events.parallel("demo", 1))

    assert ran == ["good", "bad"]
    assert len(exc.value.exceptions) == 1


def test_serial_stops_at_bail():
    ctx = Context.root()
    seen: list[int] = []

    def first(_):
        seen.append(1)
        return "stop"

    def second(_):
        seen.append(2)

    ctx.on("demo", first)
    ctx.on("demo", second)
    result = asyncio.run(ctx.events.serial("demo", 0))
    assert result == "stop"
    assert seen == [1]


def test_bail_is_synchronous_and_stops():
    ctx = Context.root()
    seen: list[int] = []

    ctx.on("demo", lambda _: (seen.append(1), "found")[1])
    ctx.on("demo", lambda _: seen.append(2))
    result = ctx.events.bail("demo", 0)
    assert result == "found"
    assert seen == [1]


def test_waterfall_composes_and_short_circuits():
    ctx = Context.root()

    async def outer(arg, next_):
        return f"outer({await next_()})"

    async def inner(arg, next_):
        return f"inner({arg}:{await next_()})"

    async def default():
        return "DEFAULT"

    ctx.on("demo", outer)
    ctx.on("demo", inner)
    result = asyncio.run(ctx.events.waterfall("demo", "x", default=default))
    assert result == "outer(inner(x:DEFAULT))"


def test_waterfall_veto_without_next():
    ctx = Context.root()

    async def outer(arg, next_):
        return "VETO"

    async def inner(arg, next_):
        return "should-not-run"

    ctx.on("demo", outer)
    ctx.on("demo", inner)
    result = asyncio.run(ctx.events.waterfall("demo", "x", default=lambda: "DEFAULT"))
    assert result == "VETO"


def test_waterfall_listener_can_rewrite():
    ctx = Context.root()

    async def rewrite(arg, next_):
        result = await next_()
        return result * 2

    ctx.on("demo", rewrite)
    result = asyncio.run(ctx.events.waterfall("demo", 21, default=lambda: 21))
    assert result == 42


# ---------------------------------------------------------------------------
# 7. 流水线顺序：cordis.yaml 行序交换后服务可用性结果不变
# ---------------------------------------------------------------------------

def test_load_order_independent_of_declaration_order():
    """交换 Provider/Consumer 的声明顺序，最终状态一致（依赖驱动）。"""
    for order in (("provider", "consumer"), ("consumer", "provider")):
        ctx = Context.root()

        class Provider:
            name = "provider"

            def apply(self, ctx_, config):  # noqa: ANN001
                ctx_.provide("tools", object())

        class Consumer:
            name = "consumer"
            inject = ("tools",)

            def apply(self, ctx_, config):  # noqa: ANN001
                ctx_.provide("consumer_svc", True)

        plugins = {"provider": Provider, "consumer": Consumer}
        fibers = [ctx.plugin(plugins[name]()) for name in order]
        assert all(f.state is FiberState.ACTIVE for f in fibers), order


# ---------------------------------------------------------------------------
# 附加：服务解析错误类型区分（规格 4.2）
# ---------------------------------------------------------------------------

def test_service_not_found_vs_unavailable():
    ctx = Context.root()

    with pytest.raises(CordisError) as exc:
        ctx.resolve("nope")
    assert exc.value.code == "SERVICE_NOT_FOUND"

    # 有等待者（提供者存在但依赖未满足）→ SERVICE_UNAVAILABLE
    ctx._registry._waiters.setdefault("tools", set())
    class Waiting:
        name = "waiting"
        inject = ("tools",)
        def apply(self, ctx_, config):  # noqa: ANN001
            pass

    w = ctx.plugin(Waiting())
    assert w.state is FiberState.PENDING
    with pytest.raises(CordisError) as exc:
        ctx.resolve("tools")
    assert exc.value.code == "SERVICE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 附加：Service 基类构造即注册
# ---------------------------------------------------------------------------

def test_service_constructor_registers():
    ctx = Context.root()

    class MySvc(Service):
        def __init__(self, ctx_):  # noqa: ANN001
            super().__init__(ctx_, "mysvc")
            self.value = 123

    svc = MySvc(ctx)
    assert ctx.mysvc is svc
    assert ctx["mysvc"].value == 123


# ---------------------------------------------------------------------------
# 附加：pydantic Config 校验
# ---------------------------------------------------------------------------

class DemoToolsConfig(BaseModel):
    max_parallel: int = 4


def test_plugin_config_validation_ok():
    ctx = Context.root()
    got: list[Any] = []

    class P:
        name = "p"
        Config = DemoToolsConfig

        def apply(self, ctx_, config):  # noqa: ANN001
            got.append(config)

    fiber = ctx.plugin(P(), {"max_parallel": 2})
    assert fiber.state is FiberState.ACTIVE
    assert got[0].max_parallel == 2


def test_plugin_config_validation_fails_loud():
    ctx = Context.root()

    class P:
        name = "p"
        Config = DemoToolsConfig

        def apply(self, ctx_, config):  # noqa: ANN001
            pass

    with pytest.raises(ValidationError):
        ctx.plugin(P(), {"max_parallel": "not-an-int"})


# ---------------------------------------------------------------------------
# 附加：on() 监听者随 fiber 卸载自动撤销
# ---------------------------------------------------------------------------

def test_listener_removed_on_unload():
    ctx = Context.root()
    seen: list[int] = []

    class P:
        name = "p"

        def apply(self, ctx_, config):  # noqa: ANN001
            ctx_.on("demo", lambda v: seen.append(v))

    fiber = ctx.plugin(P())
    ctx.emit("demo", 1)
    assert seen == [1]

    asyncio.run(fiber.unload())
    ctx.emit("demo", 2)
    assert seen == [1]  # 不再收到


def test_once_listener_fires_once():
    ctx = Context.root()
    seen: list[int] = []

    class P:
        name = "p"

        def apply(self, ctx_, config):  # noqa: ANN001
            ctx_.once("demo", lambda v: seen.append(v))

    ctx.plugin(P())
    ctx.emit("demo", 1)
    ctx.emit("demo", 2)
    assert seen == [1]


# ---------------------------------------------------------------------------
# 附加：waterfall 会 await 同步监听者与异步监听者混排
# ---------------------------------------------------------------------------

def test_waterfall_mixed_sync_and_async_listeners():
    ctx = Context.root()

    def sync_listener(arg, next_):
        return arg + 1

    async def async_listener(arg, next_):
        val = await next_()
        return val * 10

    ctx.on("demo", sync_listener)
    ctx.on("demo", async_listener)
    result = asyncio.run(ctx.events.waterfall("demo", 1, default=lambda: 1))
    # sync_listener(1, next) -> 1 + 1 = 2
    assert result == 2


# ---------------------------------------------------------------------------
# 附加：effect 的调用前检查（卸载中 / 已 disposed）
# ---------------------------------------------------------------------------

def test_effect_after_disposed_raises():
    ctx = Context.root()
    asyncio.run(ctx.fiber.unload())

    with pytest.raises(CordisError) as exc:
        ctx.effect(lambda: None)
    assert exc.value.code == "INACTIVE_EFFECT"


# ---------------------------------------------------------------------------
# 附加：scope 作用域（单层）
# ---------------------------------------------------------------------------

def test_scoped_context_has_own_fiber_stack():
    root = Context.root()
    key = object()
    scope = root.scoped(key)

    assert scope._scope_key is key
    assert scope.fiber is not root.fiber
    # 服务表共享
    root.provide("shared_svc", 7)
    assert scope.shared_svc == 7

    disposed: list[str] = []
    scope.effect(lambda: (disposed.append("up"),
                          lambda: disposed.append("down"))[1])
    assert disposed == ["up"]
    # 卸载 scope 不影响 root
    asyncio.run(scope.fiber.unload())
    assert disposed == ["up", "down"]
    assert root.fiber.disposables  # root 仍有自己的


def test_scoped_on_removed_on_scope_unload():
    root = Context.root()
    scope = root.scoped(object())
    seen: list[int] = []
    scope.on("demo", lambda v: seen.append(v))

    root.emit("demo", 1)
    assert seen == [1]

    asyncio.run(scope.fiber.unload())
    root.emit("demo", 2)
    assert seen == [1]


# ---------------------------------------------------------------------------
# 附加：DUPLICATE_SERVICE
# ---------------------------------------------------------------------------

def test_duplicate_service_raises():
    ctx = Context.root()
    ctx.provide("dup", 1)
    with pytest.raises(CordisError) as exc:
        ctx.provide("dup", 2)
    assert exc.value.code == "DUPLICATE_SERVICE"
