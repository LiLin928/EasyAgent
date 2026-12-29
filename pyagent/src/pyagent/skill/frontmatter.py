"""SKILL.md 的 frontmatter 解析。

格式（YAML frontmatter + Markdown 正文）：

```markdown
---
name: code-review
description: 一句话描述
when-to-use: 什么时候该用（可选）
disable-model-invocation: false
user-invocable: true
---
正文…
```

对应 dsh skill-filesystem 的 frontmatter 字段（`name` / `description` /
`when-to-use` / `disable-model-invocation` / `user-invocable`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml


@dataclass
class ParsedSkill:
    """一份 SKILL.md 的解析结果。"""

    name: str
    description: str
    content: str                       # 正文（去掉 frontmatter）
    when_to_use: str | None = None
    model_invocable: bool = True
    user_invocable: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


class FrontmatterError(ValueError):
    """frontmatter 不合法（缺字段 / YAML 语法错）。"""


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """把 ``---\\nYAML\\n---\\n正文`` 拆成 (metadata, body)。

    没有 frontmatter → ``({}, 全文)``；YAML 语法错误 → 抛 FrontmatterError。
    """
    if not text.startswith("---"):
        return {}, text
    # 第一个 --- 必须在首行（允许前后空白）
    lines = text.splitlines(keepends=True)
    if lines[0].strip() != "---":
        return {}, text
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        # 没有闭合的 frontmatter：当普通正文
        return {}, text
    raw = "".join(lines[1:end_idx])
    body = "".join(lines[end_idx + 1:])
    try:
        meta = yaml.safe_load(raw) if raw.strip() else {}
    except yaml.YAMLError as exc:
        raise FrontmatterError(f"invalid YAML frontmatter: {exc}") from exc
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise FrontmatterError("frontmatter must be a mapping")
    return meta, body


def parse_skill_markdown(text: str, *, fallback_name: str) -> ParsedSkill:
    """解析一份 SKILL.md 文本；缺 description → 抛 FrontmatterError。

    ``fallback_name``：frontmatter 没写 name 时用目录名 / 文件名。
    """
    meta, body = split_frontmatter(text)
    name = str(meta.get("name") or fallback_name).strip()
    description = str(meta.get("description") or "").strip()
    if not description:
        raise FrontmatterError("skill description is required")
    when_to_use = meta.get("when-to-use")
    if when_to_use is not None:
        when_to_use = str(when_to_use).strip() or None

    def _bool(key: str, default: bool) -> bool:
        v = meta.get(key, default)
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() not in ("false", "0", "no", "")
        return bool(v)

    return ParsedSkill(
        name=name,
        description=description,
        content=body.lstrip("\n"),
        when_to_use=when_to_use,
        model_invocable=not _bool("disable-model-invocation", False),
        user_invocable=_bool("user-invocable", True),
        metadata=meta,
    )
