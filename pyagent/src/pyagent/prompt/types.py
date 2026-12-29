"""提示词数据结构：PromptSection / ContextSection / ToolProviderResult / PromptAssembly。

对应 dsh: packages/core/system-prompt/src/index.ts。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


@dataclass
class PromptSection:
    """① 静态/动态段落（对应 dsh PromptSection）。"""

    name: str
    order: int = 0
    text: str | Callable[["PromptContext"], str] = ""
    # 是否参与 {{var}} 插值
    interpolate: bool = False
    # 独占：在 waterfall 之后恢复为唯一段。两个 complete 段即装配失败
    complete: bool = False


@dataclass
class ContextSection:
    """② 运行时上下文（最后以 user 角色快照落地）。"""

    name: str
    order: int = 0
    text: Callable[["PromptContext"], str] = lambda ctx: ""


@dataclass
class ToolProviderResult:
    """③ 工具提供者。"""

    schemas: tuple[dict[str, Any], ...] = ()
    # restriction 之前的名字全集，用于区分"配置打错"与"故意隐藏"
    known_names: tuple[str, ...] = ()


@dataclass
class PromptContext:
    """装配/渲染时传给各 provider 的运行时上下文（对应 dsh PromptContext）。"""

    agent: Any = None
    session: Any = None
    cwd: str | None = None
    sandbox_mode: str | None = None
    approval_policy: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class PromptAssembly:
    """装配结果（未插值；渲染时才替换变量）。"""

    sections: tuple[PromptSection, ...] = ()
    contexts: tuple[ContextSection, ...] = ()
    tools: ToolProviderResult = field(default_factory=ToolProviderResult)
    variables: Mapping[str, str] = field(default_factory=dict)
    # complete 段在排序后 sections 中的下标（若存在）
    complete_index: int | None = None


# ---------------------------------------------------------------------------
# 顺序：集中分配（对应 dsh SECTION_ORDERS / CONTEXT_ORDERS）
# ---------------------------------------------------------------------------

SECTION_ORDERS = {
    "HARNESS_IDENTITY": -1000,
    "DEPLOYMENT_PERSONA": 0,
    "PLAN_POLICY": 500,
    "TOOL_USAGE": 1000,
    "TOOL_BASH": 1100,
    "TOOL_FS": 1200,
    "TOOL_SUBAGENT": 1300,
    "TOOLS_SDK": 5000,
    "DELIVERABLE_REFERENCES": 9000,
    "HARNESS_SOURCE": 10000,
    "DEPLOYMENT_SUFFIX": 10200,
}

CONTEXT_ORDERS = {
    "WORKING_DIRECTORY": 100,
    "SANDBOX_POLICY": 110,
    "APPROVAL_POLICY": 115,
    "SUBAGENT_DELEGATION": 120,
    "HARNESS_SOURCE": 200,
}


class MultipleCompleteSectionsError(Exception):
    """两个 complete 段 → 装配失败（无法决定谁赢）。"""

    def __init__(self, names: list[str]) -> None:
        """构造多 complete 段冲突错误（记录段名）。"""
        super().__init__(f"multiple complete prompt sections: {', '.join(names)}")
        self.names = names
