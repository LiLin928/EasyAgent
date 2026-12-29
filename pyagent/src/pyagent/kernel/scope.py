"""Scope —— 作用域（单层，不做多级继承）。

对应 dsh: packages/core/scope/src/index.ts 的 ScopeKey / scope。

规格 01-kernel §3.4：
- ``ScopeKey`` 是不透明对象，按引用比较
- 某项注册要么是全局的（key is None），要么属于恰好一个 scope
- **只有两层，不做多级继承**（继承靠父子绑定的实现，本模块暂不做）

本实现提供最小可用版：``ctx.scoped(key)`` 拿到的子 Context 记录该 key，
后续模块（agent / tools / prompt）用它做"按 agent 隔离"的注册可见性。
"""

from __future__ import annotations

from typing import Any

# ScopeKey：不透明对象，按引用比较（直接用 object() 或任意对象实例）
ScopeKey = object


class Scope:
    """一个作用域：持有 key 与上下文。"""

    __slots__ = ("key", "ctx")

    def __init__(self, key: ScopeKey, ctx: Any) -> None:
        """构造作用域（key + 上下文）。"""
        self.key = key
        self.ctx = ctx

    def __repr__(self) -> str:
        """调试表示。"""
        return f"<Scope key={self.key!r}>"
