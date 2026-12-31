"""SandboxService —— ``ctx.sandbox`` + ``ctx.sandbox_policy``。

对应 dsh: packages/sandbox/sandbox/、packages/sandbox/sandbox-policy/。

职责分离：
- ``ctx.sandbox`` 只负责"怎么限制"（confine → 改写 argv）
- ``ctx.sandbox_policy`` 负责"限制多少"（按会话解析 mode + writable_roots）
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from .backends import SandboxBackend, select_backends
from .types import (
    ConfinedArgv,
    SandboxMode,
    SandboxPolicy,
    SandboxUnavailableError,
    writable_roots,
)

logger = logging.getLogger(__name__)


class SandboxService:
    """沙箱服务（挂在 ``ctx.sandbox`` 上）。"""

    def __init__(self, ctx: Any, *, backends: list[SandboxBackend] | None = None,
                 platform: str | None = None) -> None:
        """初始化沙箱服务（后端链按平台选择）。"""
        self.ctx = ctx
        self._platform = platform or sys.platform
        self._backends: list[SandboxBackend] = (
            backends if backends is not None else select_backends(self._platform)
        )

    @property
    def platform(self) -> str:
        """当前平台标识。"""
        return self._platform

    @property
    def backends(self) -> list[SandboxBackend]:
        """可用后端列表（拷贝）。"""
        return list(self._backends)

    async def confine(self, argv: list[str], policy: SandboxPolicy,
                      signal: Any = None) -> ConfinedArgv:
        """把 argv 包装成受限 argv（改写 argv，不拦截 syscall）。

        - 无可用后端 / 探针失败 → 抛 ``SandboxUnavailableError``（**绝不降级**）
        - ``danger-full-access`` 不应到这里（工具层直接 spawn）；这里若收到则报错
        """
        if policy.mode == "danger-full-access":
            # 调用方不该走沙箱；直接返回原 argv（后端="none"，不算限制）
            return ConfinedArgv(argv=tuple(argv), mode=policy.mode,
                                enforcement="partial", backend="none")
        if policy.mode not in ("read-only", "workspace-write"):
            raise SandboxUnavailableError(
                f'unknown sandbox mode "{policy.mode}"',
                mode=policy.mode, platform=self._platform,
            )
        # 按选择链逐个尝试：先平台、后探针
        for backend in self._backends:
            if not backend.supports(policy.mode):
                continue
            try:
                return await backend.confine(argv, policy, signal)
            except SandboxUnavailableError:
                continue       # 探针/backend 不可用 → 试下一个
        raise SandboxUnavailableError(
            f'sandbox mode "{policy.mode}" cannot be enforced on '
            f'{self._platform}: no available backend',
            mode=policy.mode, platform=self._platform,
        )


class SandboxPolicyService:
    """沙箱策略服务（挂在 ``ctx.sandbox_policy`` 上）。"""

    def __init__(self, ctx: Any, *, default_mode: SandboxMode = "workspace-write") -> None:
        """初始化策略服务（默认模式 + 会话覆盖）。"""
        self.ctx = ctx
        self._default_mode: SandboxMode = default_mode
        # 会话级 mode 覆盖（用户切换权限模式）
        self._session_modes: dict[str, str] = {}
        # 会话级网络放行覆盖（默认断网）
        self._session_network: dict[str, bool] = {}

    @property
    def default_mode(self) -> str:
        """默认沙箱模式。"""
        return self._default_mode

    def set_session_mode(self, session_id: str, mode: SandboxMode) -> None:
        """设置某会话的沙箱模式覆盖。"""
        self._session_modes[session_id] = mode

    def set_session_network(self, session_id: str, enabled: bool) -> None:
        """设置某会话是否允许网络（默认 False = 断网）。"""
        self._session_network[session_id] = bool(enabled)

    def resolve(self, agent: Any = None, *, cwd: str | None = None,
                session_id: str | None = None) -> SandboxPolicy:
        """为一次调用解析策略（mode + writable_roots + network）。"""
        mode = self._default_mode
        sid = session_id
        if sid is None and agent is not None:
            sid = getattr(agent, "id", None) or getattr(agent, "session_id", None)
            cwd = cwd or getattr(agent, "meta", {}).get("cwd")
            cwd = cwd or getattr(agent, "cwd", None)
        if sid is not None and sid in self._session_modes:
            mode = self._session_modes[sid]  # type: ignore[assignment]
        roots: tuple[str, ...] = ()
        if cwd:
            roots = writable_roots([cwd])
        network = bool(self._session_network.get(sid, False)) if sid is not None else False
        return SandboxPolicy(mode=mode, writable_roots=roots, network=network)
