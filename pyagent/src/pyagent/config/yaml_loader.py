"""YAML 装载：读 patch 文件（cordis.patch.yml / cordis.yaml）。

对应 dsh: cordis.yml / cordis.patch.yml 的解析。

格式（对齐 dsh PatchOptions + EntryOptions）：

```yaml
# 一个 patch 列表：（--- 分隔也可，这里用单文件一个 list）
- insert:
    - id: kernel
      name: pyagent.kernel
- id: agent
  config: { maxParallelToolCalls: 2 }
- id: tools
  disabled: true
```

条目字段：``id`` / ``name`` / ``config`` / ``disabled`` / ``group`` / ``insert``。

**精简声明**（规格 §10）：不支持 ``!!js`` 表达式，只支持字面量。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .types import Entry, Patch, PatchOrigin


class ConfigError(Exception):
    """配置加载错误（YAML 语法错、格式不对）。"""

    def __init__(self, message: str, *, source: str = "", line: int | None = None) -> None:
        """构造配置错误（带来源文件与行号）。"""
        loc = f"{source}" + (f":{line}" if line else "")
        super().__init__(f"{loc}: {message}" if loc else message)
        self.source = source
        self.line = line


def load_yaml_document(path: str | Path) -> Any:
    """读取并解析一份 YAML 文档；语法错误带文件名与行号。"""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"file not found: {p}", source=str(p)) from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        line = None
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            line = mark.line + 1
        raise ConfigError(f"YAML syntax error: {exc}", source=str(p), line=line) from exc


def _parse_entry(raw: Any, *, source: str, origin: PatchOrigin | None = None) -> Entry:
    """把 YAML 的 mapping 解析成 Entry（缺 id 抛 ConfigError）。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"entry must be a mapping, got {type(raw).__name__}", source=source)
    if "id" not in raw:
        raise ConfigError("entry is missing required field 'id'", source=source)
    return Entry(
        id=str(raw["id"]),
        name=str(raw.get("name", "")),
        config=raw.get("config"),
        disabled=bool(raw.get("disabled", False)),
        group=bool(raw.get("group", False)),
        origin=origin,
    )


def parse_patch_list(raw: Any, *, source: str = "<memory>",
                     layer: str = "overlay") -> list[Patch]:
    """把一个 YAML 列表解析为 Patch 列表。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"patch file root must be a list, got {type(raw).__name__}",
                          source=source)

    origin = PatchOrigin(layer=layer, source=source)  # type: ignore[arg-type]
    patches: list[Patch] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"patch[{i}] must be a mapping", source=source)
        insert = item.get("insert")
        parsed_insert = None
        if insert is not None:
            if not isinstance(insert, list):
                raise ConfigError(f"patch[{i}].insert must be a list", source=source)
            parsed_insert = [_parse_entry(e, source=source, origin=origin) for e in insert]
        patches.append(Patch(
            id=str(item["id"]) if "id" in item and item["id"] is not None else None,
            insert=parsed_insert,
            name=str(item["name"]) if item.get("name") is not None else None,
            config=item.get("config"),
            disabled=item.get("disabled") if "disabled" in item else None,
            origin=origin,
        ))
    return patches


def load_patch_file(path: str | Path, *, layer: str = "overlay") -> list[Patch]:
    """读一份 patch YAML 文件为 Patch 列表。"""
    raw = load_yaml_document(path)
    return parse_patch_list(raw, source=str(path), layer=layer)


def load_entries_yaml(path: str | Path) -> list[Entry]:
    """读一份**条目列表** YAML（cordis.yaml 的形态；主要用于根/组）。"""
    raw = load_yaml_document(path)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError("cordis.yaml root must be a list", source=str(path))
    return [_parse_entry(e, source=str(path)) for e in raw]
