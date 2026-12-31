"""SubagentService —— ``ctx.subagents``（provider 注册表 + 目录读取）。

对应 dsh: packages/subagent/subagent 的 SubagentRuntime（简化：无 Typert remote，
无冷恢复，只做进程内 spawn/fork 的管理入口）。

职责：
- 具名 provider 注册表（``register_provider`` / ``get_provider`` / ``providers``）；
- provider 生命周期事件（``subagent/provider-added|removed``）；
- 深度策略（``resolve_max_depth``）；
- 目录读取（``list_children`` 只读父日志；``list_descendants`` 递归读子日志）；
- 把真正的执行委托给 ``SubagentManager``（见 manager.py）。
"""

from __future__ import annotations

import logging
from typing import Any

from .catalog import SubagentCatalogEntry, fold_catalog
from .types import (
    DEFAULT_MAX_ACTIVE,
    DEFAULT_MAX_DEPTH,
    PROVIDER_ADDED_EVENT,
    PROVIDER_REMOVED_EVENT,
    SUBAGENT_CATALOG_EVENT,
    PROVIDER_NOT_FOUND,
    SubagentError,
)

logger = logging.getLogger(__name__)


class SubagentService:
    """子代理服务（挂在 ``ctx.subagents`` 上）。"""

    def __init__(self, ctx: Any, config: dict[str, Any] | None = None) -> None:
        """初始化：保存配置与 provider 表（manager 由 plugin 延迟挂上）。"""
        self.ctx = ctx
        cfg = config or {}
        self.max_depth: int = int(cfg.get("max_depth", DEFAULT_MAX_DEPTH))
        self.max_active: int = int(cfg.get("max_active_subagents", DEFAULT_MAX_ACTIVE))
        self._providers: dict[str, Any] = {}
        self._manager: Any = None

    # ------------------------------------------------------------------ provider 注册表

    def register_provider(self, provider: Any) -> Any:
        """注册一个 provider；返回 disposer。重名抛 DUPLICATE_PROVIDER。"""
        name = getattr(provider, "name", None)
        if not name:
            raise SubagentError("INVALID_PROVIDER", "provider needs a non-empty name")
        if name in self._providers:
            raise SubagentError("DUPLICATE_PROVIDER", f"provider {name!r} is already registered")
        self._providers[name] = provider

        def dispose() -> None:
            if self._providers.get(name) is provider:
                self._providers.pop(name, None)
                self._emit(PROVIDER_REMOVED_EVENT, name)

        self._emit(PROVIDER_ADDED_EVENT, provider)
        return dispose

    def get_provider(self, name: str) -> Any | None:
        return self._providers.get(name)

    def providers(self) -> list[str]:
        return list(self._providers.keys())

    def _emit(self, name: str, *args: Any) -> None:
        try:
            self.ctx.emit(name, *args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("subagent event %s emit failed: %s", name, exc)

    # ------------------------------------------------------------------ 深度策略

    def resolve_max_depth(self, configured: Any = None) -> int | None:
        """解析 ``max_depth``：`"provider-managed"` → None；省略 → 配置值。"""
        if configured == "provider-managed":
            return None
        if configured is not None:
            try:
                return int(configured)
            except (TypeError, ValueError):
                return self.max_depth
        return self.max_depth

    # ------------------------------------------------------------------ 目录读取

    def list_children(self, parent_session_id: str) -> list[SubagentCatalogEntry]:
        """读父级会话的目录（只读父日志，不加载子会话）。"""
        sessions = self.ctx.try_resolve("sessions")
        if sessions is None:
            return []
        session = sessions.get(parent_session_id)
        if session is None:
            return []
        return fold_catalog(getattr(session, "log", None) or [])

    def list_descendants(self, parent_session_id: str) -> list[dict[str, Any]]:
        """递归读可达子级目录（前序），不恢复 agent；读不到的分支跳过并记诊断。"""
        sessions = self.ctx.try_resolve("sessions")
        if sessions is None:
            return []
        rows: list[dict[str, Any]] = []
        visited: set[str] = set()

        def walk(pid: str, depth: int) -> None:
            if pid in visited:
                return
            visited.add(pid)
            for entry in self.list_children(pid):
                rows.append({
                    "id": entry.id,
                    "label": entry.label,
                    "mode": entry.mode,
                    "depth": depth + 1,
                    "parent": pid,
                })
                if entry.mode == "continuable":
                    walk(entry.id, depth + 1)

        walk(parent_session_id, 0)
        return rows

    def parent_session_of(self, child_id: str) -> str | None:
        """从 catalog 记录反查某子级的直接父会话 id（只读内存已加载会话）。"""
        sessions = self.ctx.try_resolve("sessions")
        if sessions is None:
            return None
        for sid in sessions.list_ids():
            sess = sessions.get(sid)
            for entry in fold_catalog(getattr(sess, "log", None) or []):
                if entry.id == child_id:
                    return sid
        return None

    # ------------------------------------------------------------------ 委派（委托给 manager）

    def _require_manager(self) -> Any:
        if self._manager is None:
            raise SubagentError("NO_MANAGER", "subagent manager is not attached (subagent plugin not loaded?)")
        return self._manager

    async def start_activation(self, spec: Any) -> Any:
        """启动一次受管理的委派（spec: SubagentActivationSpec）。"""
        return await self._require_manager().start_activation(spec)

    async def send_message(self, sender: Any, target_id: str, content: str, signal: Any = None) -> str:
        """向相邻 agent 发消息（返回 messageId）；权限与相邻校验由 manager 负责。"""
        return await self._require_manager().send_message(sender, target_id, content, signal)

    def interrupt(self, target_id: str, *, requester: Any) -> None:
        """请求中断目标当前轮次（保留 inbox 与后代）。"""
        self._require_manager().interrupt(target_id, requester=requester)

    async def wait_for_children(self, parent: Any) -> bool:
        """等待父级仍在跑的后代（不取消它们）；返回是否等待过。"""
        return await self._require_manager().wait_for_children(parent)

    async def drain_descendants(self, parent: Any) -> None:
        """释放父级下方的后代 activation（先子后父）。"""
        await self._require_manager().drain_descendants(parent)


__all__ = ["SubagentService"]
