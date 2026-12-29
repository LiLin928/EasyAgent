"""Service —— 服务抽象基类。

对应 dsh: vendor/cordis/src/service.ts:11 ``abstract class Service``。

**构造即注册**：子类在 ``__init__`` 里调用 ``super().__init__(ctx, "name")``，
服务立即注册到上下文；随所属 fiber 卸载自动注销。
"""

from __future__ import annotations

from typing import Any


class Service:
    """服务基类。子类构造时完成注册。"""

    def __init__(self, ctx: Any, name: str) -> None:
        """构造服务并立即注册到 ctx（构造即 provide）。"""
        self.ctx = ctx
        self.name = name
        # 构造即注册；随当前 fiber 卸载自动注销
        ctx.provide(name, self)

    def __repr__(self) -> str:
        """调试表示（显示服务名）。"""
        return f"<{type(self).__name__} name={self.name!r}>"
