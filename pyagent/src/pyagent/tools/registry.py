"""工具注册表：作用域化可见集（global + scoped layers + restrict）。

对应 dsh: packages/core/tools/src/index.ts + packages/core/scope/src/。

- ``register(def)``：global context → 注册到全局层；scoped context → 注册到该 scope 层
- ``restrict(allow=, deny=)``：**只在 scoped context 可用**；只过滤"继承面"（不剥离本层注册）
- ``visible(scope)``：逐层继承，**近祖遮远祖**；最后应用 restriction
- 被过滤掉的工具"既不出现在提示词中，也拒绝执行"（与不存在无法区分）
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from pyagent.kernel.scope import ScopeKey

from .types import ToolDefinition

logger = logging.getLogger(__name__)


@dataclass
class Restriction:
    allow: set[str] | None = None
    deny: set[str] | None = None


@dataclass
class ToolLayer:
    entries: dict[str, ToolDefinition] = field(default_factory=dict)
    restrictions: list[Restriction] = field(default_factory=list)

    def is_empty(self) -> bool:
        """该层是否既无条目也无 restriction。"""
        return not self.entries and not self.restrictions


class ToolRegistry:
    """作用域化工具注册表（对应 dsh ScopedLayers + ToolRegistry）。"""

    def __init__(self, ctx: Any) -> None:
        """初始化注册表（全局层 + scoped 层 + 父链）。"""
        self._ctx = ctx
        self._global: dict[str, ToolDefinition] = {}
        self._scoped: dict[ScopeKey, ToolLayer] = {}
        # 父链：child scope → parent scope（支持"近祖遮远祖"）
        self._parents: dict[ScopeKey, ScopeKey] = {}
        # disposers（供 effect 撤销）
        self._disposers: list[Callable[[], None]] = []

    # ------------------------------------------------------------------ 父链

    def bind_parent(self, child: ScopeKey, parent: ScopeKey) -> None:
        """绑定 scope 父子关系（子可见祖先的层）。"""
        self._parents[child] = parent

    def chain_layers(self, scope: ScopeKey | None) -> list[ToolLayer]:
        """从根到叶的层链（祖先先，自己最后）。"""
        if scope is None:
            return []
        chain: list[ToolLayer] = []
        seen: set[ScopeKey] = set()
        cur: ScopeKey | None = scope
        while cur is not None and cur not in seen:
            seen.add(cur)
            layer = self._scoped.get(cur)
            if layer is not None:
                chain.append(layer)
            cur = self._parents.get(cur)
        chain.reverse()          # 祖先先
        return chain

    def _layer(self, scope: ScopeKey) -> ToolLayer:
        """取该 scope 的层（不存在则创建）。"""
        layer = self._scoped.get(scope)
        if layer is None:
            layer = ToolLayer()
            self._scoped[scope] = layer
        return layer

    # ------------------------------------------------------------------ 注册

    def register(self, definition: ToolDefinition, *,
                 scope: ScopeKey | None = None,
                 owner_ctx: Any = None) -> Callable[[], None]:
        """注册一个工具；返回 disposer。

        - ``scope is None`` → 注册到全局层
        - ``scope`` 给定 → 注册到该 scope 的层
        - 同层重名 → ValueError（dsh 要求重复注册失败）
        """
        target = self._global if scope is None else self._layer(scope).entries
        if definition.name in target:
            raise ValueError(f'tool "{definition.name}" is already registered in this layer')

        # 记录它是何时注册的：用 effect 挂到当前 ctx 的 fiber 上
        def execute() -> Callable[[], None]:
            """execute：把工具放入目标层并返回注销 disposer。"""
            target[definition.name] = definition

            def dispose() -> None:
                """dispose：从目标层移除该注册。"""
                if target.get(definition.name) is definition:
                    target.pop(definition.name, None)

            return dispose

        eff_ctx = owner_ctx if owner_ctx is not None else self._ctx
        return eff_ctx.effect(execute, f"tools.register({definition.name})")

    # ------------------------------------------------------------------ restrict

    def restrict(self, *, scope: ScopeKey,
                 allow: list[str] | None = None,
                 deny: list[str] | None = None) -> Callable[[], None]:
        """限制该 scope 的"继承面"（全局 + 祖先层）；**不剥离本层注册**。

        - 只能在 scoped context 上调用
        - 空 filter → ValueError
        - 多个 restriction 取**交集**
        """
        if scope is None:
            raise ValueError("restrict requires a scoped context")
        if not allow and not deny:
            raise ValueError("empty filter: pass allow and/or deny")

        restriction = Restriction(
            allow=set(allow) if allow is not None else None,
            deny=set(deny) if deny is not None else None,
        )
        layer = self._layer(scope)

        def execute() -> Callable[[], None]:
            """execute：把 restriction 追加到该 scope 层。"""
            layer.restrictions.append(restriction)

            def dispose() -> None:
                """dispose：从目标层移除该注册。"""
                try:
                    layer.restrictions.remove(restriction)
                except ValueError:
                    pass

            return dispose

        return self._ctx.effect(execute, "tools.restrict")

    # ------------------------------------------------------------------ 可见集

    def visible(self, scope: ScopeKey | None = None) -> dict[str, ToolDefinition]:
        """计算某 scope 的可见工具集。

        逐层继承（近祖遮远祖），最后应用 restriction 过滤。
        """
        result: dict[str, ToolDefinition] = dict(self._global)
        chain = self.chain_layers(scope)
        for layer in chain:
            for name, entry in layer.entries.items():
                result[name] = entry

        return apply_restrictions(result, chain)

    def schemas(self, scope: ScopeKey | None = None) -> list[dict[str, Any]]:
        """给模型看的工具 schema 列表。

        **注意**：``timeout_ms`` 永远不下发（timing 与 termination 分离）。
        """
        out = []
        for name, defn in self.visible(scope).items():
            out.append({
                "name": defn.name,
                "description": defn.description,
                "parameters": defn.parameters,
            })
        return out

    def all_names(self) -> tuple[str, ...]:
        """restriction 之前的名字全集（供 tools 层区分"配置打错"与"故意隐藏"）。"""
        names: set[str] = set(self._global)
        for layer in self._scoped.values():
            names.update(layer.entries)
        return tuple(sorted(names))

    def get(self, name: str, scope: ScopeKey | None = None) -> ToolDefinition | None:
        """按名字取可见工具（scope 内）。"""
        return self.visible(scope).get(name)


def apply_restrictions(
    visible: dict[str, ToolDefinition],
    chain: list[ToolLayer],
) -> dict[str, ToolDefinition]:
    """按层链上的 restriction 过滤"继承面"（多个取交集）。

    注意：restriction 只作用于继承面；**本层注册**（chain 最后一层）的
    工具不受本层 restriction 影响 —— 具体见 ``visible_restrictable``。
    """
    # 本层（最后一层）的注册不受 restriction 影响
    own: set[str] = set(chain[-1].entries) if chain else set()

    for layer in chain:
        for f in layer.restrictions:
            for name in list(visible):
                if name in own:
                    continue                  # 不剥离本层注册
                if f.deny and name in f.deny:
                    visible.pop(name, None)
                elif f.allow is not None and name not in f.allow:
                    visible.pop(name, None)
    return visible


def restrictable_names(scope: ScopeKey | None,
                       registry: ToolRegistry) -> set[str]:
    """该 scope 可以 restrict 的名字（= 继承面，不含本层注册）。"""
    inherited: set[str] = set(registry._global)
    for layer in registry.chain_layers(scope):
        inherited.update(layer.entries)
    return inherited
