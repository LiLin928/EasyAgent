"""沙箱后端：改写 argv + 逐平台选择链 + 功能性探针。

对应 dsh: packages/sandbox/sandbox-local/src/index.ts、profiles.ts。

**核心机制是"改写 argv"**（不拦截系统调用）：
    confine(argv, policy) -> ConfinedArgv  （新 argv 交给 subprocess spawn）
失败抛 SandboxUnavailableError，**绝不返回未包装的 argv**。
"""

from __future__ import annotations

import asyncio
import shutil
import sys
from abc import ABC, abstractmethod
from typing import Any

from .types import (
    ConfinedArgv,
    SandboxPolicy,
    SandboxUnavailableError,
    canonical_path,
)


class SandboxBackend(ABC):
    """沙箱后端契约（对应 dsh: SandboxBackend）。"""

    @abstractmethod
    def supports(self, mode: str) -> bool:
        """该后端是否支持给定模式。"""
        ...

    @abstractmethod
    async def confine(self, argv: list[str], policy: SandboxPolicy,
                      signal: "Any | None" = None) -> ConfinedArgv:
        """把 argv 包装成受限 argv（失败抛 SandboxUnavailableError）。"""
        ...

    async def probe(self) -> bool:
        """功能性探针：当前环境能否用本后端。"""
        return True


# ---------------------------------------------------------------------------
# bwrap profile
# ---------------------------------------------------------------------------


def bwrap_profile_args(policy: SandboxPolicy) -> list[str]:
    """拼装 bwrap 参数（对应 dsh profiles.ts）。

    关键：
    - ``--unshare-pid`` 私有 PID 命名空间（防止 procfs magic link 绕过挂载）；
    - ``--unshare-net`` 断网（除非 ``policy.network=True``）；
    - 读隔离：只挂必要系统目录（``/usr`` ``/bin`` ``/lib`` ``/lib64`` ``/etc``），
      **不挂 ``/home`` ``/root``**（除非 ``policy.extra_ro_roots`` 显式指定）。
    """
    args: list[str] = [
        "--dev", "/dev",                # 全新 /dev（不暴露宿主设备）
        "--unshare-pid",                # 私有 PID 命名空间 ★
        "--die-with-parent",            # 父进程死了自己跟着死
        "--proc", "/proc",
    ]
    # 读隔离：只读挂必要目录（不再 --ro-bind / /）
    for ro_root in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
        args.extend(["--ro-bind", ro_root, ro_root])
    for extra in policy.extra_ro_roots or ():
        args.extend(["--ro-bind", extra, extra])
    if policy.mode == "workspace-write":
        for root in policy.writable_roots:
            args.extend(["--bind", root, root])    # 可写工作区
        args.extend(["--tmpfs", "/tmp"])           # 私有临时区
    if not policy.network:
        args.append("--unshare-net")               # 默认断网
    return args


# ---------------------------------------------------------------------------
# Bwrap 后端
# ---------------------------------------------------------------------------


class BwrapBackend(SandboxBackend):
    """Linux bwrap 后端（enforcement=full）。"""

    def __init__(self, *, timeout_ms: int = 5000,
                 bwrap_path: str | None = None) -> None:
        """构造 bwrap 后端（探测超时 + 可选二进制路径）。"""
        self._timeout_ms = timeout_ms
        self._bwrap_path = bwrap_path
        self._probe_cache: bool | None = None

    def supports(self, mode: str) -> bool:
        """bwrap 只支持 read-only / workspace-write。"""
        return mode in ("read-only", "workspace-write")

    def _binary(self) -> str | None:
        """定位 bwrap 二进制（显式路径优先，否则 which）。"""
        if self._bwrap_path is not None:
            return self._bwrap_path
        return shutil.which("bwrap")

    async def probe(self) -> bool:
        """功能性探针：**用真实 profile 跑一次**（不是存在性检测）。"""
        if self._probe_cache is not None:
            return self._probe_cache
        self._probe_cache = await asyncio.to_thread(self._probe_sync)
        return self._probe_cache

    def _probe_sync(self) -> bool:
        """同步探针：用真实 profile 跑一次 `-- true` 看退出码。"""
        import subprocess
        binary = self._binary()
        if binary is None:
            return False
        try:
            probe = subprocess.run(
                [binary, *bwrap_profile_args(SandboxPolicy(mode="read-only",
                                                           writable_roots=())),
                 "--", "true"],
                timeout=self._timeout_ms / 1000,
                capture_output=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return probe.returncode == 0

    async def confine(self, argv: list[str], policy: SandboxPolicy,
                      signal: Any = None) -> ConfinedArgv:
        """用 bwrap profile 包装 argv（enforcement=full）。"""
        if not self.supports(policy.mode):
            raise SandboxUnavailableError(
                f'sandbox mode "{policy.mode}" is not supported by bwrap',
                mode=policy.mode, platform=sys.platform)
        if not await self.probe():
            raise SandboxUnavailableError(
                f'bwrap is unavailable on this host (probe failed)',
                mode=policy.mode, platform=sys.platform)
        binary = self._binary() or "bwrap"
        # 工作区路径规范化
        norm = SandboxPolicy(
            mode=policy.mode,
            writable_roots=tuple(canonical_path(r) for r in policy.writable_roots),
            temp_roots=policy.temp_roots,
            network=policy.network,
            extra_ro_roots=policy.extra_ro_roots,
        )
        return ConfinedArgv(
            argv=(binary, *bwrap_profile_args(norm), "--", *argv),
            mode=policy.mode,
            enforcement="full",
            backend="bwrap",
            network_enforcement="none" if policy.network else "full",
        )


# ---------------------------------------------------------------------------
# Landlock 回退后端
# ---------------------------------------------------------------------------


class LandlockBackend(SandboxBackend):
    """Linux Landlock 回退后端（enforcement=partial）。

    本实现不做 C11 原生 addon（规格 08 简化声明）：
    - 若系统有外部 landlock 启动器 → 使用；
    - 否则抛 SandboxUnavailableError（fail-closed）。
    """

    def __init__(self, *, launcher_path: str | None = None,
                 timeout_ms: int = 5000) -> None:
        """构造 Landlock 回退后端。"""
        self._launcher_path = launcher_path
        self._timeout_ms = timeout_ms
        self._probe_cache: bool | None = None

    def supports(self, mode: str) -> bool:
        """Landlock 支持 read-only / workspace-write。"""
        return mode in ("read-only", "workspace-write")

    def _launcher(self) -> str | None:
        """定位 landlock 启动器（显式路径或 which）。"""
        if self._launcher_path is not None:
            return self._launcher_path
        return shutil.which("landlock-restrict")

    async def probe(self) -> bool:
        """功能性探针（带缓存）。"""
        if self._probe_cache is not None:
            return self._probe_cache
        self._probe_cache = await asyncio.to_thread(self._probe_sync)
        return self._probe_cache

    def _probe_sync(self) -> bool:
        """同步探针：用 profile 跑一次。"""
        import subprocess
        launcher = self._launcher()
        if launcher is None:
            return False
        try:
            probe = subprocess.run(
                [launcher, *landlock_grant_args(SandboxPolicy(mode="read-only")),
                 "--", "true"],
                timeout=self._timeout_ms / 1000, capture_output=True)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return probe.returncode == 0

    async def confine(self, argv: list[str], policy: SandboxPolicy,
                      signal: Any = None) -> ConfinedArgv:
        """用 landlock 启动器包装 argv（enforcement=partial）。"""
        launcher = self._launcher()
        if launcher is None:
            raise SandboxUnavailableError("landlock launcher missing",
                                          mode=policy.mode, platform=sys.platform)
        ok = await self.probe()
        if not ok:
            raise SandboxUnavailableError("landlock unusable on this kernel",
                                          mode=policy.mode, platform=sys.platform)
        return ConfinedArgv(
            argv=(launcher, *landlock_grant_args(policy), "--", *argv),
            mode=policy.mode,
            enforcement="partial",
            backend="landlock",
        )


def landlock_grant_args(policy: SandboxPolicy) -> list[str]:
    """Landlock 权限参数（最小实现：读写根白名单）。"""
    args = ["--ro", "/"]
    if policy.mode == "workspace-write":
        for root in policy.writable_roots:
            args.extend(["--rw", canonical_path(root)])
    return args


# ---------------------------------------------------------------------------
# 逐平台选择链
# ---------------------------------------------------------------------------


def select_backends(platform: str | None = None) -> list[SandboxBackend]:
    """按平台返回后端链（先平台、后探针）。

    - ``linux``：bwrap → landlock
    - ``win32``：Windows ACL 受限令牌（partial，写/删限制）
    - ``darwin``：空链 → fail-closed（本实现不做 Seatbelt）
    """
    p = platform or sys.platform
    match p:
        case "linux":
            return [BwrapBackend(), LandlockBackend()]
        case "win32":
            from .win_acl import WinAclBackend
            return [WinAclBackend()]
        case "darwin":
            return []
        case _:
            return []
