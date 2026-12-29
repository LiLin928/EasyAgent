"""技能工具：``skill``（按需加载）与 ``create_skill``（自动创建）。

- ``skill({name})``：校验 → 策略 → 读正文 → 返回 ``<skill_content>``
- ``create_skill({name, description, when_to_use?, content})``：写 ``<project>/.dsh/skills/<name>/SKILL.md``

`create_skill` 是本实现新增（dsh 没有「自动创建」入口）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pyagent.tools.types import ToolDefinition, ToolOutputDefinition, ToolRunContext

from .filesystem import PROJECT_SKILLS_DIR, find_project_root
from .render import render_skill_content
from .types import is_skill_name

# ---------------------------------------------------------------------------
# skill —— 加载使用
# ---------------------------------------------------------------------------


def _text_block(text: str) -> dict[str, Any]:
    """构造一个文本内容块。"""
    return {"type": "text", "text": text}


def _current_cwd(run_ctx: ToolRunContext | None) -> str:
    """取当前 cwd：会话 cwd → 进程 cwd。"""
    session = getattr(run_ctx, "session", None) if run_ctx is not None else None
    cwd = getattr(session, "cwd", None) if session is not None else None
    return cwd or os.getcwd()


async def _skill_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """`skill` 工具：按名字加载一个 skill 的完整指令。"""
    name = str(args.get("name", "")).strip()
    ctx = getattr(run_ctx, "ctx", None)
    skills = ctx.try_resolve("skills") if ctx is not None else None
    if skills is None:
        raise RuntimeError("skills service is not available")
    if not is_skill_name(name):
        raise ValueError(f'invalid skill name: "{name}"')
    scope = getattr(run_ctx, "agent", None)
    definition = await skills.get(name, cwd=_current_cwd(run_ctx), scope=scope)
    if definition is None:
        raise ValueError(f'skill "{name}" is not available')
    if not definition.invocation.model_invocable:
        raise ValueError(f'skill "{name}" is not available')
    return {"name": definition.name, "text": render_skill_content(definition)}


def _skill_render(args: Any, value: Any) -> list[Any]:
    """skill 工具结果渲染。"""
    return [_text_block(value["text"])]


skill_tool = ToolDefinition(
    name="skill",
    description=(
        "Load the full instructions for a skill. Call it before acting on a task "
        "that names or clearly matches a skill in the session skill catalog."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The exact skill name from the available skills list."},
        },
        "required": ["name"],
    },
    output=ToolOutputDefinition(schema={"type": "object"}, render=_skill_render),
    execute=_skill_exec,
    is_concurrency_safe=lambda args: True,
)

# ---------------------------------------------------------------------------
# create_skill —— 自动创建（项目级）
# ---------------------------------------------------------------------------


def _render_skill_markdown(name: str, description: str, content: str,
                           when_to_use: str | None = None) -> str:
    """生成 SKILL.md 文本（frontmatter + 正文）。"""
    lines = ["---", f"name: {name}", f"description: {description}"]
    if when_to_use:
        lines.append(f"when-to-use: {when_to_use}")
    lines.append("---")
    lines.append("")
    lines.append(content)
    return "\n".join(lines) + ("\n" if content and not content.endswith("\n") else "")


def _validate_new_name(name: str) -> None:
    """校验新建 skill 的名字：kebab-case，且不含路径穿越。"""
    if not is_skill_name(name):
        raise ValueError(f'invalid skill name: "{name}" (must be kebab-case)')
    if any(ch in name for ch in ("/", "\\", "..")):
        raise ValueError(f'invalid skill name: "{name}"')


async def _create_skill_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """`create_skill` 工具：把新 skill 写进项目级 `.dsh/skills/<name>/SKILL.md`。"""
    name = str(args.get("name", "")).strip()
    description = str(args.get("description", "")).strip()
    content = str(args.get("content", ""))
    when_to_use = args.get("when_to_use")
    when_to_use = str(when_to_use).strip() if when_to_use else None
    _validate_new_name(name)
    if not description:
        raise ValueError("description is required")

    project_root = find_project_root(_current_cwd(run_ctx))
    skill_dir = os.path.join(project_root, PROJECT_SKILLS_DIR, name)
    target_path = os.path.join(skill_dir, "SKILL.md")
    rel = f"{PROJECT_SKILLS_DIR.replace(os.sep, '/')}/{name}/SKILL.md"

    text = _render_skill_markdown(name, description, content, when_to_use)
    data = text.encode("utf-8")

    ctx = getattr(run_ctx, "ctx", None)
    fs = ctx.try_resolve("fs") if ctx is not None else None
    if fs is not None:
        # 走 fs 服务：read（记录观测）/ CreateIfAbsent（已存在 → FS_ALREADY_EXISTS）
        from pyagent.fs.types import CreateIfAbsent, FsError, FsTarget

        os.makedirs(skill_dir, exist_ok=True)
        target = FsTarget(absolute_path=target_path, display_path=rel)
        try:
            await fs.read(target)
        except FsError:
            pass    # 不存在 → 视为 absent（正常）
        intent = CreateIfAbsent()
        try:
            await fs.write(target, data, intent)
        except FsError as exc:
            if exc.code == "FS_ALREADY_EXISTS":
                raise ValueError(f'skill "{name}" already exists') from None
            raise
    else:
        # 无 fs 服务：回退 pathlib（不覆盖已有文件）
        if os.path.exists(target_path):
            raise ValueError(f'skill "{name}" already exists')
        Path(skill_dir).mkdir(parents=True, exist_ok=True)
        Path(target_path).write_bytes(data)

    return {"name": name, "path": rel}


def _create_skill_render(args: Any, value: Any) -> list[Any]:
    """create_skill 结果渲染。"""
    return [_text_block(f'created skill "{value["name"]}" at {value["path"]}')]


create_skill_tool = ToolDefinition(
    name="create_skill",
    description=(
        "Create a new project-level skill file (.dsh/skills/<name>/SKILL.md). "
        "Use this to save a reusable workflow you learned. Fails if the skill already exists."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "kebab-case skill name"},
            "description": {"type": "string", "description": "One-line description shown in the skill catalog"},
            "when_to_use": {"type": "string", "description": "Optional: when to use this skill"},
            "content": {"type": "string", "description": "Markdown body of the skill (instructions)"},
        },
        "required": ["name", "description", "content"],
    },
    output=ToolOutputDefinition(schema={"type": "object"}, render=_create_skill_render),
    execute=_create_skill_exec,
    is_concurrency_safe=lambda args: False,
)
