"""沙箱数据结构：模式、策略、受限 argv、错误。

对应 dsh: packages/sandbox/sandbox/src/index.ts。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Literal

# 三种模式（只管文件效果）
SandboxMode = Literal["read-only", "workspace-write", "danger-full-access"]

CONFINED_MODES = ("read-only", "workspace-write")


@dataclass(frozen=True)
class SandboxPolicy:
    """一次调用的沙箱策略（对应 dsh SandboxExecutionPolicy）。"""

    mode: str = "workspace-write"
    writable_roots: tuple[str, ...] = ()
    temp_roots: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfinedArgv:
    """confine() 的产物：要 spawn 的 argv + 事实。"""

    argv: tuple[str, ...]
    mode: str
    # enforcement 完整度：partial 表示当前平台只治理了模式承诺的子集
    enforcement: Literal["full", "partial"] = "full"
    backend: Literal["bwrap", "landlock", "windows-acl", "none"] = "none"


class SandboxUnavailableError(Exception):
    """沙箱不可用（无后端 / 探测失败）—— **绝不降级为无约束运行**。"""

    def __init__(self, message: str, *, mode: str, platform: str) -> None:
        """构造沙箱不可用错误（带 mode 与 platform）。"""
        super().__init__(message)
        self.mode = mode
        self.platform = platform


# ---------------------------------------------------------------------------
# 路径规范化（写白名单）
# ---------------------------------------------------------------------------


def canonical_path(p: str) -> str:
    """取真实路径（符号链接解析；bwrap 按解析后路径匹配）。"""
    import os
    return os.path.realpath(p)


def writable_roots(roots: list[str]) -> tuple[str, ...]:
    """把 roots 规范化（白名单必须对齐真实路径）。"""
    return tuple(canonical_path(r) for r in roots)


def is_within_roots(path: str, roots: tuple[str, ...]) -> bool:
    """path（规范化后）是否在某个 root 之内。

    用 ``os.path.commonpath`` 比较（正确处理 Windows 反斜杠与大小写等）。
    """
    import os
    try:
        real = os.path.realpath(path)
    except OSError:
        real = path
    for root in roots:
        try:
            common = os.path.commonpath([real, root])
        except ValueError:
            continue                 # 不同盘符等 → 不在
        if common == root:
            return True
    return False
