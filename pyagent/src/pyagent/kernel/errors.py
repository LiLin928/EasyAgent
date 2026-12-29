"""内核错误类型。

对应 dsh: vendor/cordis/src/fiber.ts 的 ValidationError 与 CordisError。
"""

from __future__ import annotations

from typing import Any


class CordisError(Exception):
    """内核级错误（带结构化 code）。

    code 取值：
    - ``INACTIVE_EFFECT``      卸载中注册 effect
    - ``DUPLICATE_SERVICE``    重复提供同名服务
    - ``PLUGIN_FAILED``        插件 apply 抛出
    - ``CIRCULAR_SCOPE_PARENT`` scope 父子成环
    - ``SERVICE_UNAVAILABLE``  提供者存在但依赖未满足
    - ``SERVICE_NOT_FOUND``    无人提供
    """

    def __init__(self, code: str, message: str | None = None, *,
                 cause: BaseException | None = None) -> None:
        """构造内核错误（带结构化 code 与可选 cause）。"""
        super().__init__(message or code)
        self.code = code
        self.cause = cause


class ValidationError(TypeError):
    """插件 Config 校验失败（pydantic 校验器抛出的错误包装）。"""

    def __init__(self, issues: list[Any]) -> None:
        """构造配置校验错误（格式化 issues）。"""
        lines = "\n".join(f"  - {i}" for i in issues)
        super().__init__(f"invalid config:\n{lines}")
        self.name = "ValidationError"
        self.issues = list(issues)
