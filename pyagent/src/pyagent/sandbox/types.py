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
    # 网络：默认断网（bwrap 加 --unshare-net）；True 时放行（留白名单代理口子）
    network: bool = False
    # 额外只读挂载根（读隔离收紧后的逃生口）
    extra_ro_roots: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConfinedArgv:
    """confine() 的产物：要 spawn 的 argv + 事实。"""

    argv: tuple[str, ...]
    mode: str
    # enforcement 完整度：partial 表示当前平台只治理了模式承诺的子集
    enforcement: Literal["full", "partial"] = "full"
    backend: Literal["bwrap", "landlock", "windows-acl", "none"] = "none"
    # 网络限制的强制程度：full（--unshare-net）/ none（平台不支持断网）
    network_enforcement: Literal["full", "none"] = "none"


# ---------------------------------------------------------------------------
# 环境变量最小化（scrub_env）
# ---------------------------------------------------------------------------

#: 允许透传给沙箱子进程的最小环境变量白名单（按名字大写比较）。
ENV_KEEP: frozenset[str] = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "LANG", "TERM", "SHELL", "PWD", "USER",
})

#: 名字里含这些片段的一律剔除（key / token 类敏感变量）。
ENV_DENY_FRAGMENTS: tuple[str, ...] = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "API", "AUTH",
)


def scrubbed_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """返回给沙箱子进程的最小环境变量集合。

    - 只保留 ``ENV_KEEP`` 白名单内的变量；
    - 名字含 ``ENV_DENY_FRAGMENTS`` 任意片段的一律剔除（如 DEEPSEEK_API_KEY）；
    - ``base`` 省略时取 ``os.environ``；传入自定义 dict 时同样过滤。

    目的：防止沙箱里一句 ``env`` 把宿主密钥打出来（sandbox-check §1.4）。
    """
    import os

    src = os.environ if base is None else base
    out: dict[str, str] = {}
    for name, value in src.items():
        upper = name.upper()
        if upper not in ENV_KEEP:
            continue
        if any(frag in upper for frag in ENV_DENY_FRAGMENTS):
            continue
        out[name] = value
    return out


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
