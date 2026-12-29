"""技能渲染：`<skill_content>` 块（照 dsh 的 renderSkillContent 形状）。

```
<skill_content name="code-review">
<skill_resources>
Base directory for this skill: <dir>
Resolve relative paths mentioned by this skill against the base directory before using them. Load referenced resources only as needed.
Scripts directory: <dir>/scripts
</skill_resources>

<skill_instructions>
…正文…
</skill_instructions>
</skill_content>
```
"""

from __future__ import annotations

from .types import SkillDefinition, SkillSummary


def _escape_attr(value: str) -> str:
    """把属性值里的特殊字符转义（XML 属性）。"""
    return (value.replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _escape_text(value: str) -> str:
    """把文本里的 XML 特殊字符转义。"""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_skill_resources(skill: SkillSummary | SkillDefinition) -> list[str]:
    """生成 `<skill_resources>` 内部的说明行。"""
    lines: list[str] = []
    if skill.directory:
        lines.append(
            f"Base directory for this skill: {_escape_text(skill.directory)}")
        lines.append(
            "Resolve relative paths mentioned by this skill against the base "
            "directory before using them. Load referenced resources only as needed.")
    if skill.scripts_dir:
        lines.append(f"Scripts directory: {_escape_text(skill.scripts_dir)}")
    if not lines:
        lines.append(
            f'Resources for this skill are managed by provider "{_escape_text(skill.provider)}".')
        lines.append("Load referenced resources only as needed.")
    return lines


def render_skill_content(skill: SkillDefinition) -> str:
    """渲染一份已加载的 skill（供 `skill` 工具结果使用）。"""
    lines = [
        f'<skill_content name="{_escape_attr(skill.name)}">',
        "<skill_resources>",
        *render_skill_resources(skill),
        "</skill_resources>",
        "",
        "<skill_instructions>",
        skill.content,
        "</skill_instructions>",
        "</skill_content>",
    ]
    return "\n".join(lines)


def render_catalog_entries(summaries: list[SkillSummary], *,
                           description_max_length: int = 500) -> list[str]:
    """生成 `<available_skills>` 的条目行（只 name + description）。"""
    lines: list[str] = []
    for s in summaries:
        desc = s.description
        if len(desc) > description_max_length:
            desc = desc[:description_max_length]
        lines.append(f"- name: {s.name}")
        lines.append(f"  description: {_escape_text(desc)}")
    return lines


CATALOG_TEMPLATE = """<system-reminder>
A skill is a reusable set of task-specific instructions. The following skills are available in this session:

<available_skills>
{entries}
</available_skills>

If the user names a skill, or the task clearly matches a skill's description, call the `skill` tool with the exact skill name before taking task actions. Load all applicable skills, then follow their full instructions. This catalog contains summaries only; do not infer or follow a skill's instructions until it has been loaded.
</system-reminder>"""


def render_catalog_message(summaries: list[SkillSummary], *,
                           description_max_length: int = 500) -> str:
    """渲染整条 `<available_skills>` 目录消息（system-reminder）。"""
    entries = "\n".join(render_catalog_entries(
        summaries, description_max_length=description_max_length))
    return CATALOG_TEMPLATE.format(entries=entries)
