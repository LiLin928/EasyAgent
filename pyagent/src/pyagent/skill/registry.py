"""SkillsService —— ``ctx.skills``：skill 注册表（提供者合并 + 作用域 + 按名字解析）。

对应 dsh: packages/skill/skill/src/index.ts。

本实现刻意简化：
- **不做缓存**（每次 list 现扫；get 每次重读）
- 不做 provider 失效事件 / chokidar 监听
- 只做 provider 注册与运行时注册两种来源
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from .types import (
    DEFAULT_RANK,
    SkillCandidate,
    SkillDefinition,
    SkillLookupOptions,
    SkillProvider,
    SkillSummary,
    is_skill_name,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkillSnapshot:
    """一次目录快照：排序后的摘要 + 是否完整（所有 provider 都没出错）。"""

    skills: list[SkillSummary] = field(default_factory=list)
    complete: bool = True


class SkillsService:
    """技能注册表（挂在 ``ctx.skills`` 上）。"""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        # provider 顺序 = 注册顺序（同 rank 时先注册的赢）
        self._providers: list[tuple[str, SkillProvider]] = []
        # scope 层：scope key → 该层的 runtime 注册表
        self._scopes: dict[Any, dict[str, SkillDefinition]] = {}
        # scope 层 provider：scope key → provider 列表（供插件按作用域挂 provider）
        self._scope_providers: dict[Any, list[tuple[str, SkillProvider]]] = {}

    # ------------------------------------------------------------------ 注册

    def register_provider(self, name: str, provider: SkillProvider, *,
                          scope: Any = None) -> Callable[[], None]:
        """注册一个技能提供者（返回 disposer；注册即 effect）。"""
        entry = (name, provider)

        def execute() -> Callable[[], None]:
            if scope is None:
                self._providers.append(entry)
            else:
                self._scope_providers.setdefault(scope, []).append(entry)

            def dispose() -> None:
                try:
                    if scope is None:
                        self._providers.remove(entry)
                    else:
                        self._scope_providers.get(scope, []).remove(entry)
                except ValueError:
                    pass

            return dispose

        return self.ctx.effect(execute, f"skills.provider({name})")

    def register(self, skill: SkillDefinition, *, scope: Any = None) -> Callable[[], None]:
        """运行时注册一个 skill（内存里，provider 标为 runtime）。"""
        name = skill.name

        def execute() -> Callable[[], None]:
            target = self._scopes.setdefault(scope, {}) if scope is not None else \
                self._runtime_global()
            # 运行时「先注册者赢」：已存在则只警告
            if name in target:
                logger.warning("skill %r already registered; runtime registration ignored", name)
            else:
                target[name] = skill

            def dispose() -> None:
                if target.get(name) is skill:
                    target.pop(name, None)

            return dispose

        return self.ctx.effect(execute, f"skills.register({name})")

    def _runtime_global(self) -> dict[str, SkillDefinition]:
        # global 层的 runtime skill 存在 _scopes[None] 里
        return self._scopes.setdefault(None, {})

    # ------------------------------------------------------------------ 查询

    def _providers_for(self, scope: Any) -> list[tuple[str, SkillProvider]]:
        """该 scope 可见的 provider（global + scope 链，近的先用）。"""
        out: list[tuple[str, SkillProvider]] = []
        if scope is not None:
            out.extend(self._scope_providers.get(scope, ()))
        out.extend(self._providers)
        return out

    def _runtime_for(self, scope: Any) -> dict[str, SkillDefinition]:
        """该 scope 可见的 runtime skill（近的遮蔽远的）。"""
        merged: dict[str, SkillDefinition] = {}
        merged.update(self._scopes.get(None, {}))
        if scope is not None:
            merged.update(self._scopes.get(scope, {}))
        return merged

    async def list(self, *, cwd: str | None = None, scope: Any = None,
                   signal: Any = None) -> list[SkillSummary]:
        """列出可见 skill（按 name 排序；同层 rank 小赢 → provider 顺序）。"""
        snap = await self.snapshot(cwd=cwd, scope=scope, signal=signal)
        return snap.skills

    async def snapshot(self, *, cwd: str | None = None, scope: Any = None,
                       signal: Any = None) -> SkillSnapshot:
        """一次完整的目录观察（摘要 + 完整性）。"""
        options = SkillLookupOptions(cwd=cwd, signal=signal)
        complete = True
        # (rank, provider_index, name) → candidate
        best: dict[str, tuple[tuple[int, int], SkillCandidate]] = {}

        # 运行时注册的 skill 作为 rank=0 的候选（与 global 一样参与去重）
        for idx, (name, definition) in enumerate(self._runtime_for(scope).items()):
            if not is_skill_name(name):
                continue
            cand = SkillCandidate(summary=_summary_of(definition))
            key = (0, idx)          # 运行时 rank 最高
            cur = best.get(name)
            if cur is None or key < cur[0]:
                best[name] = (key, cand)

        for p_idx, (pname, provider) in enumerate(self._providers_for(scope)):
            try:
                candidates = await provider.list(options)
            except Exception as exc:  # noqa: BLE001
                logger.warning("skill provider %r list() failed: %s", pname, exc)
                complete = False
                continue
            for c_idx, cand in enumerate(candidates or ()):
                if not is_skill_name(cand.summary.name):
                    logger.warning("skill with invalid name %r skipped", cand.summary.name)
                    continue
                key = (cand.summary.rank, p_idx * 1000 + c_idx)
                cur = best.get(cand.summary.name)
                if cur is None or key < cur[0]:
                    best[cand.summary.name] = (key, cand)

        ordered = sorted(
            (cand.summary for _, cand in best.values()),
            key=lambda s: s.name,
        )
        return SkillSnapshot(skills=ordered, complete=complete)

    async def get(self, name: str, *, cwd: str | None = None, scope: Any = None,
                  signal: Any = None) -> SkillDefinition | None:
        """按名字取完整定义（每次重新读正文，不缓存）。"""
        if not is_skill_name(name):
            return None
        # 1) runtime 注册优先（近的赢）
        runtime = self._runtime_for(scope)
        if name in runtime:
            return runtime[name]
        # 2) provider 候选：找到赢家候选 → 让该 provider 读正文
        options = SkillLookupOptions(cwd=cwd, signal=signal)
        best: tuple[tuple[int, int], SkillProvider, SkillCandidate] | None = None
        for p_idx, (pname, provider) in enumerate(self._providers_for(scope)):
            try:
                candidates = await provider.list(options)
            except Exception as exc:  # noqa: BLE001
                logger.warning("skill provider %r list() failed: %s", pname, exc)
                continue
            for c_idx, cand in enumerate(candidates or ()):
                if cand.summary.name != name:
                    continue
                key = (cand.summary.rank, p_idx * 1000 + c_idx)
                if best is None or key < best[0]:
                    best = (key, provider, cand)
        if best is None:
            return None
        _, provider, cand = best
        try:
            definition = await provider.get(cand, options)
        except Exception as exc:  # noqa: BLE001
            logger.warning("skill provider %r get(%r) failed: %s",
                           getattr(provider, "name", "?"), name, exc)
            return None
        return definition


def _summary_of(d: SkillDefinition) -> SkillSummary:
    """SkillDefinition → SkillSummary（去掉正文）。"""
    return SkillSummary(
        name=d.name, description=d.description, when_to_use=d.when_to_use,
        invocation=d.invocation, source=d.source, provider=d.provider,
        rank=0, path=d.path, directory=d.directory, scripts_dir=d.scripts_dir,
    )
