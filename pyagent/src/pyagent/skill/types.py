"""技能（skill）数据结构：摘要 / 定义 / 候选 / provider 协议。

对应 dsh: packages/skill/skill/src/index.ts。
本实现**简化**：不含 provider 缓存/失效事件、只做 directory 形态的 resourceBase
（详见 specs/12-skill.md §13）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

# skill 名字：kebab-case（与 dsh 相同）
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

DEFAULT_RANK = 100
# 目录里 description 的截断长度（dsh 的 catalogDescriptionMaxLength 默认 500）
DESCRIPTION_MAX_LENGTH = 500


def is_skill_name(name: str) -> bool:
    """判断是否是合法的 skill 名字（kebab-case）。"""
    return bool(SKILL_NAME_RE.match(name or ""))


@dataclass(frozen=True)
class SkillInvocation:
    """两个独立的调用开关（对应 dsh SkillInvocationPolicy）。"""

    model_invocable: bool = True      # 目录/`skill` 工具是否可见
    user_invocable: bool = True       # 人类入口（本实现无 UI 入口，仅保留字段）


@dataclass(frozen=True)
class SkillSummary:
    """目录/列表里用的摘要（不含正文）。"""

    name: str
    description: str
    when_to_use: str | None = None
    invocation: SkillInvocation = field(default_factory=SkillInvocation)
    source: str = "project-dsh"       # project-dsh | user-dsh | runtime
    provider: str = "filesystem"
    rank: int = DEFAULT_RANK
    # SKILL.md 的绝对路径（元数据用；模型目录里不下发）
    path: str | None = None
    # skill 目录 = resourceBase（directory 形态）
    directory: str | None = None
    # <directory>/scripts 存在时为该路径
    scripts_dir: str | None = None


@dataclass(frozen=True)
class SkillDefinition(SkillSummary):
    """完整定义：摘要 + 正文（去掉 frontmatter 后的 Markdown）。"""

    content: str = ""


@dataclass(frozen=True)
class SkillCandidate:
    """provider → registry 的候选（summary + 不透明 locator）。"""

    summary: SkillSummary
    locator: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SkillLookupOptions:
    """单次查询的上下文：cwd 影响工作区本地发现；signal 可取消。"""

    cwd: str | None = None
    signal: Any = None


class SkillProvider(Protocol):
    """技能来源提供者协议（对应 dsh SkillProvider）。"""

    name: str

    async def list(self, options: SkillLookupOptions) -> list[SkillCandidate]:
        """列出当前可用的 skill 候选。"""
        ...

    async def get(self, candidate: SkillCandidate,
                  options: SkillLookupOptions) -> SkillDefinition | None:
        """读取一个候选的完整定义（正文）；不再存在时返回 None。"""
        ...
