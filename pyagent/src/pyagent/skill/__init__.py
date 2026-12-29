"""pyagent.skill — 技能（skill）：目录注入 + 按需加载 + 自动创建。

对应 dsh: packages/skill/{skill,skill-filesystem,tool-skill}。
参考 EasyRag 的「技能=复合指令包」概念（见 specs/12-skill.md §2.1）。
"""

from .filesystem import (
    PROJECT_SKILLS_DIR,
    USER_SKILLS_DIR,
    FilesystemSkillProvider,
    find_project_root,
)
from .frontmatter import (
    FrontmatterError,
    ParsedSkill,
    parse_skill_markdown,
    split_frontmatter,
)
from .registry import SkillSnapshot, SkillsService
from .render import (
    render_catalog_message,
    render_skill_content,
    render_skill_resources,
)
from .tool import create_skill_tool, skill_tool
from .types import (
    DESCRIPTION_MAX_LENGTH,
    SKILL_NAME_RE,
    SkillCandidate,
    SkillDefinition,
    SkillInvocation,
    SkillLookupOptions,
    SkillProvider,
    SkillSummary,
    is_skill_name,
)

__all__ = [
    "SkillsService",
    "SkillSnapshot",
    "SkillSummary",
    "SkillDefinition",
    "SkillCandidate",
    "SkillInvocation",
    "SkillLookupOptions",
    "SkillProvider",
    "is_skill_name",
    "SKILL_NAME_RE",
    "DESCRIPTION_MAX_LENGTH",
    "FilesystemSkillProvider",
    "find_project_root",
    "PROJECT_SKILLS_DIR",
    "USER_SKILLS_DIR",
    "parse_skill_markdown",
    "split_frontmatter",
    "ParsedSkill",
    "FrontmatterError",
    "render_skill_content",
    "render_skill_resources",
    "render_catalog_message",
    "skill_tool",
    "create_skill_tool",
]
