"""本地文件系统技能提供者：扫 ``<project_root>/.dsh/skills/``。

对应 dsh: packages/skill/skill-filesystem/src/index.ts（简化：只做项目级目录，
不做 chokidar 监听 / 多根 rank）。

两种形态：
- 目录包：``<root>/<name>/SKILL.md``
- 单文件：``<root>/<name>.md``

名字：frontmatter 的 ``name`` 优先（需 kebab-case）；缺省用目录名 / 文件名。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from .frontmatter import FrontmatterError, parse_skill_markdown
from .types import (
    SkillCandidate,
    SkillDefinition,
    SkillInvocation,
    SkillLookupOptions,
    SkillSummary,
    is_skill_name,
)

logger = logging.getLogger(__name__)

PROJECT_SKILLS_DIR = os.path.join(".dsh", "skills")
USER_SKILLS_DIR = os.path.join(os.path.expanduser("~"), ".dsh", "skills")


def find_project_root(cwd: str | None = None) -> str:
    """找项目根：从 cwd 向上找包含 ``.git`` 的祖先；找不到用 cwd 自身。"""
    start = os.path.abspath(cwd or os.getcwd())
    cur = start
    while True:
        if os.path.isdir(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return start
        cur = parent


class FilesystemSkillProvider:
    """从项目（及可选用户级）目录发现 skill。"""

    name = "filesystem"

    def __init__(self, *, include_user: bool = False) -> None:
        self._include_user = include_user

    # ------------------------------------------------------------------ 根

    def _roots(self, cwd: str | None) -> list[tuple[str, int, str]]:
        """返回 [(目录, rank, source), ...]，按 rank 升序。"""
        roots: list[tuple[str, int, str]] = [
            (os.path.join(find_project_root(cwd), PROJECT_SKILLS_DIR), 100, "project-dsh"),
        ]
        if self._include_user:
            roots.append((USER_SKILLS_DIR, 400, "user-dsh"))
        return roots

    # ------------------------------------------------------------------ list

    async def list(self, options: SkillLookupOptions) -> list[SkillCandidate]:
        """扫描各根下的 skill（只读元数据，不进正文）。"""
        return await asyncio.to_thread(self._list_sync, options.cwd)

    def _list_sync(self, cwd: str | None) -> list[SkillCandidate]:
        out: list[SkillCandidate] = []
        for root, rank, source in self._roots(cwd):
            if not os.path.isdir(root):
                continue
            try:
                entries = sorted(os.listdir(root))
            except OSError:
                continue
            for entry in entries:
                if entry.startswith("."):
                    continue
                path = os.path.join(root, entry)
                candidate = self._candidate_from_entry(path, entry, root, rank, source)
                if candidate is not None:
                    out.append(candidate)
        return out

    def _candidate_from_entry(self, path: str, entry: str, root: str,
                              rank: int, source: str) -> SkillCandidate | None:
        """由根下的一个条目构造候选（目录包 / 单文件）。"""
        if os.path.isdir(path):
            skill_md = os.path.join(path, "SKILL.md")
            if not os.path.isfile(skill_md):
                return None
            fallback_name = entry
            skill_dir = path
            md_path = skill_md
        elif entry.endswith(".md"):
            fallback_name = entry[:-3]
            skill_dir = root
            md_path = path
        else:
            return None
        try:
            text = Path(md_path).read_text(encoding="utf-8")
            parsed = parse_skill_markdown(text, fallback_name=fallback_name)
        except (OSError, FrontmatterError) as exc:
            logger.warning("skill at %s skipped: %s", md_path, exc)
            return None
        if not is_skill_name(parsed.name):
            logger.warning("skill at %s has invalid name %r; skipped", md_path, parsed.name)
            return None
        scripts_dir = os.path.join(skill_dir, "scripts") if os.path.isdir(
            os.path.join(skill_dir, "scripts")) else None
        summary = SkillSummary(
            name=parsed.name,
            description=parsed.description,
            when_to_use=parsed.when_to_use,
            invocation=SkillInvocation(
                model_invocable=parsed.model_invocable,
                user_invocable=parsed.user_invocable,
            ),
            source=source,
            provider=self.name,
            rank=rank,
            path=md_path,
            directory=skill_dir,
            scripts_dir=scripts_dir,
        )
        return SkillCandidate(
            summary=summary,
            locator={"path": md_path, "directory": skill_dir, "name": parsed.name},
        )

    # ------------------------------------------------------------------ get

    async def get(self, candidate: SkillCandidate,
                  options: SkillLookupOptions) -> SkillDefinition | None:
        """重新读该候选的 SKILL.md 并返回完整定义（文件没了 → None）。"""
        return await asyncio.to_thread(self._get_sync, candidate)

    def _get_sync(self, candidate: SkillCandidate) -> SkillDefinition | None:
        md_path = candidate.locator.get("path") or candidate.summary.path
        if not md_path:
            return None
        try:
            text = Path(md_path).read_text(encoding="utf-8")
        except OSError:
            return None
        fallback = candidate.locator.get("name") or candidate.summary.name
        try:
            parsed = parse_skill_markdown(text, fallback_name=fallback)
        except FrontmatterError:
            return None
        if parsed.name != candidate.summary.name:
            return None
        scripts_dir = candidate.summary.scripts_dir
        return SkillDefinition(
            name=parsed.name,
            description=parsed.description,
            when_to_use=parsed.when_to_use,
            invocation=SkillInvocation(
                model_invocable=parsed.model_invocable,
                user_invocable=parsed.user_invocable,
            ),
            source=candidate.summary.source,
            provider=candidate.summary.provider,
            rank=candidate.summary.rank,
            path=md_path,
            directory=candidate.summary.directory,
            scripts_dir=scripts_dir,
            content=parsed.content,
        )
