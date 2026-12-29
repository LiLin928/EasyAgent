"""提示词渲染：排序 → 插值 → 拼接 / complete 独占。

对应 dsh: packages/core/system-prompt 的 ``render()`` / ``interpolate()``。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Mapping

from .types import (
    ContextSection,
    MultipleCompleteSectionsError,
    PromptAssembly,
    PromptContext,
    PromptSection,
)

logger = logging.getLogger(__name__)

VAR_RE = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")


def section_text(section: PromptSection, ctx: PromptContext | None = None) -> str:
    """求一个段落的文本（静态字符串 or 每次求值的 callable）。"""
    t = section.text
    if callable(t):
        return t(ctx)
    return t


def interpolate(text: str, variables: Mapping[str, str]) -> str:
    """替换 ``{{var}}``；**未定义变量保留原文并 warn**（不中止）。"""
    def sub(m: re.Match[str]) -> str:
        """替换单个 {{var}} 匹配：未定义变量保留原文并 warn。"""
        name = m.group(1)
        if name in variables:
            return variables[name]
        logger.warning("prompt variable %r is undefined; leaving {{%s}} as-is", name, name)
        return m.group(0)

    return VAR_RE.sub(sub, text)


def sort_sections(sections: tuple[PromptSection, ...] | list[PromptSection],
                  ) -> list[PromptSection]:
    """按 order 排序；同 order 按 name 排序（保证确定性，不依赖 dict 顺序）。"""
    return sorted(sections, key=lambda s: (s.order, s.name))


def check_complete(sections: list[PromptSection]) -> int | None:
    """找出 complete 段下标；两个及以上 → 抛 MultipleCompleteSectionsError。"""
    complete_idx = [i for i, s in enumerate(sections) if s.complete]
    if len(complete_idx) > 1:
        names = [sections[i].name for i in complete_idx]
        raise MultipleCompleteSectionsError(names)
    return complete_idx[0] if complete_idx else None


def render(assembly: PromptAssembly, ctx: PromptContext | None = None) -> str:
    """渲染整份系统提示。

    - 按 order 排序（同 order 按 name）
    - 逐段求值 + （若 ``interpolate``）插值
    - ``complete`` 段独占：其余段全被丢弃
    - 空段过滤；用 ``\\n\\n`` 拼接（段间空行，否则模型易把相邻段读成同一段）
    """
    ordered = sort_sections(assembly.sections)

    # complete 独占（先确定，避免对其它段做无谓求值/插值）
    complete_idx = check_complete(ordered)
    if complete_idx is not None:
        s = ordered[complete_idx]
        text = section_text(s, ctx)
        if s.interpolate:
            text = interpolate(text, assembly.variables)
        return text

    parts: list[str] = []
    for s in ordered:
        text = section_text(s, ctx)
        if s.interpolate:
            text = interpolate(text, assembly.variables)
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def render_context(contexts: tuple[ContextSection, ...] | list[ContextSection],
                   ctx: PromptContext) -> str:
    """渲染运行时上下文（以 user 角色快照落地）。

    只重算 runtime context 提供者 —— 不重跑 sections/tools/variables。
    """
    ordered = sorted(contexts, key=lambda c: (c.order, c.name))
    parts = [c.text(ctx) for c in ordered]
    parts = [p for p in parts if p]
    return "\n\n".join(parts)


def join_context_sections(contexts: list[str], *, prefix: str | None = None) -> str:
    """把渲染后的上下文段落拼成快照文本（dsh 的措辞：supersedes）。"""
    body = "\n\n".join(p for p in contexts if p)
    if not body:
        return ""
    header = prefix or (
        "Current runtime context. This snapshot supersedes earlier "
        "runtime-context snapshots."
    )
    return f"{header}\n\n{body}"
