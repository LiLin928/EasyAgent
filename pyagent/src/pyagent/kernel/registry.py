"""插件注册表 + Plugin 三形态规范化。

对应 dsh: vendor/cordis/src/registry.ts + context.ts 中的 ``plugin()`` / ``inject()``。

Plugin 三形态（dsh registry.ts:120-133）：
- 函数：``def my_plugin(ctx, config)``（也兼容单参数 ``def my_plugin(ctx)``）
- 类：``class MyPlugin: ...``（实例化即 apply，``__init__(ctx, config)``）
- 对象：``class ToolsPlugin: ... def apply(self, ctx, config)``

**依赖驱动**：``inject`` 不是启动时检查，而是持续跟踪 —— 依赖服务消失则
插件被卸载并回到 ``PENDING``；服务回来则自动重载。所以 ``cordis.yaml``
里的行序不代表加载顺序。
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any

from .errors import ValidationError
from .fiber import Fiber


@dataclass
class PluginSpec:
    """规范化后的插件元数据 + apply 入口。

    三种输入形态都被 ``normalize_plugin()`` 归一化成这个结构。
    """

    name: str
    inject: tuple[str, ...]
    apply: Any  # Callable[[Context, Any], Any] —— 返回值可能是 awaitable
    config_model: Any = None  # pydantic BaseModel 类（可选）


def normalize_plugin(p: Any) -> PluginSpec:
    """把三种形态的插件统一为 ``PluginSpec``。"""
    # 形态 3：对象，有 apply 方法
    if hasattr(p, "apply") and callable(p.apply):
        name = getattr(p, "name", None) or type(p).__name__
        inject = tuple(getattr(p, "inject", ()) or ())
        config_model = getattr(p, "Config", None)
        return PluginSpec(name=name, inject=inject, apply=p.apply, config_model=config_model)

    # 形态 2：类（实例化即 apply）
    if isinstance(p, type):
        name = getattr(p, "name", None) or p.__name__
        inject = tuple(getattr(p, "inject", ()) or ())
        config_model = getattr(p, "Config", None)

        def apply_ctor(ctx: Any, config: Any) -> Any:
            """类形态 apply：实例化（__init__(ctx, config)）。"""
            return p(ctx, config)

        return PluginSpec(name=name, inject=inject, apply=apply_ctor, config_model=config_model)

    # 形态 1：函数 / callable
    if callable(p):
        name = getattr(p, "name", None) or getattr(p, "__name__", "anonymous")
        inject = tuple(getattr(p, "inject", ()) or ())
        config_model = getattr(p, "Config", None)
        return PluginSpec(name=name, inject=inject, apply=_adapt_callable(p),
                          config_model=config_model)

    raise TypeError(f"invalid plugin: {p!r} (expected function, class, or object with apply)")


def _adapt_callable(fn: Any) -> Any:
    """函数形态兼容两种签名：``fn(ctx)`` 与 ``fn(ctx, config)``。

    规格的规范签名是 ``(ctx, config)``；单参数写法是常见便利形式，做一次
    签名检查后自适应（不改变签名含义）。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn

    params = list(sig.parameters.values())
    positional = [
        pr for pr in params
        if pr.kind in (inspect.Parameter.POSITIONAL_ONLY,
                       inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(pr.kind is inspect.Parameter.VAR_POSITIONAL for pr in params)

    if has_varargs or len(positional) >= 2:
        return fn

    def apply_one(ctx: Any, config: Any) -> Any:
        """单参数签名的适配：只传 ctx。"""
        return fn(ctx)

    return apply_one


def validate_config(spec: PluginSpec, config: Any) -> Any:
    """用 pydantic 校验配置；非法则抛 ``ValidationError``。"""
    model = spec.config_model
    if model is None:
        return config
    if config is None:
        config = {}
    try:
        return model.model_validate(config)
    except Exception as exc:  # pydantic.ValidationError 等
        issues = getattr(exc, "errors", None)
        if callable(issues):
            try:
                issue_list = issues()
            except Exception:
                issue_list = [str(exc)]
        else:
            issue_list = [str(exc)]
        raise ValidationError(issue_list) from exc


class RegistryService:
    """插件注册表：记录所有 fibers 与"谁在等什么服务"。

    挂在 ``ctx.registry`` 上（由 Context 创建并共享）。
    依赖驱动的「唤醒」由 Context 的 ``_notify_provided`` / ``_notify_unprovided``
    驱动；这里只保存状态。
    """

    def __init__(self, ctx: Any) -> None:
        """初始化注册表（等待者表 + fiber 列表）。"""
        self._ctx = ctx
        # 服务名 → 等待它的 fiber 集合
        self._waiters: dict[str, set[Fiber]] = {}
        self._all: list[Fiber] = []

    # ------------------------------------------------------------------ 查询

    def all(self) -> list[Fiber]:
        """全部已注册的 fiber（含 pending / failed / disposed）。"""
        return list(self._all)

    def register_fiber(self, fiber: Fiber) -> None:
        """登记一个新建的 fiber（由 Context.plugin 调用）。"""
        self._all.append(fiber)

    def waiters_of(self, name: str) -> set[Fiber]:
        """等待某个服务的 fiber 集合（诊断用）。"""
        return set(self._waiters.get(name, ()))

    # ------------------------------------------------------------------ 等待表

    def add_waiter(self, name: str, fiber: Fiber) -> None:
        """登记一个等待某服务的 fiber。"""
        self._waiters.setdefault(name, set()).add(fiber)

    def remove_waiter(self, name: str, fiber: Fiber) -> None:
        """移除一个等待某服务的 fiber。"""
        waiters = self._waiters.get(name)
        if waiters:
            waiters.discard(fiber)
