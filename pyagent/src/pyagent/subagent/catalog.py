"""父级子代理目录（catalog）的纯函数折叠。

对应 dsh: packages/subagent/subagent/src/catalog.ts。

父级会话日志里追加 ``subagent/catalog`` 事实（仅记日志、非 surface），
记录每个直接子级的 ``child_id / label / mode / created_at``。
`list_children` 只读父级日志，不加载/恢复任何子会话。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .types import SUBAGENT_CATALOG_EVENT, SubagentCatalogData


@dataclass(frozen=True)
class SubagentCatalogEntry:
    """父级目录里的一条直接子级记录。"""

    id: str
    label: str = ""
    mode: str = "continuable"
    created_at: float = 0.0
    provider: str = ""


def fold_catalog(events: Iterable[Any]) -> list[SubagentCatalogEntry]:
    """从父级会话事件序列折叠出目录条目（按事件顺序，同一 child_id 只保留首次）。

    纯函数：相同输入 → 相同输出；不修改入参。
    """
    seen: set[str] = set()
    out: list[SubagentCatalogEntry] = []
    for ev in events:
        if getattr(ev, "type", None) != SUBAGENT_CATALOG_EVENT:
            continue
        data = getattr(ev, "data", None)
        if isinstance(data, SubagentCatalogData):
            child_id, label, mode, created_at, provider = (
                data.child_id, data.label, data.mode, data.created_at, data.provider)
        elif isinstance(data, dict):
            child_id = str(data.get("child_id") or "")
            label = str(data.get("label") or "")
            mode = str(data.get("mode") or "continuable")
            created_at = float(data.get("created_at") or 0.0)
            provider = str(data.get("provider") or "")
        else:
            continue
        if not child_id or child_id in seen:
            continue
        seen.add(child_id)
        out.append(SubagentCatalogEntry(
            id=child_id, label=label, mode=mode,
            created_at=created_at, provider=provider,
        ))
    return out


__all__ = ["SubagentCatalogEntry", "fold_catalog"]
