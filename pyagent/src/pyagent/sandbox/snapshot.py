"""工作区快照 / 还原（轻量版，进程内）。

对应 sandbox-check §1.6 的“状态还原”：任务结束后清理临时产物或从快照恢复。

- ``snapshot_workspace(root, max_bytes=...)``：遍历工作区文件，记录相对路径 + 内容；
- ``restore_workspace(root, snap)``：把新增文件删除、被修改/删除的文件还原；
- 只支持进程内快照（不落盘），超出大小上限抛 ``SnapshotTooLargeError``。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 默认快照大小上限（50MB）。
DEFAULT_MAX_BYTES = 50 * 1024 * 1024

#: 快照时忽略的目录名。
IGNORED_DIRS: frozenset[str] = frozenset({
    ".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
})


class SnapshotTooLargeError(Exception):
    """快照超过大小上限。"""


@dataclass
class Snapshot:
    """一次工作区快照（进程内，内容驻留内存）。"""

    root: str
    files: dict[str, bytes] = field(default_factory=dict)
    total_bytes: int = 0


def _walk_files(root: Path):
    """遍历工作区文件（跳过忽略目录与符号链接）。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            try:
                if p.is_symlink():
                    continue
                if p.is_file():
                    yield p
            except OSError:
                continue


def snapshot_workspace(root: str | os.PathLike[str], *,
                       max_bytes: int = DEFAULT_MAX_BYTES) -> Snapshot:
    """对工作区做一次内存快照（记录每个文件的相对路径与内容）。"""
    root_path = Path(root)
    snap = Snapshot(root=str(root_path))
    if not root_path.exists():
        return snap
    for p in _walk_files(root_path):
        rel = str(p.relative_to(root_path))
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if snap.total_bytes + len(data) > max_bytes:
            raise SnapshotTooLargeError(
                f"workspace snapshot exceeds {max_bytes} bytes (at {rel})"
            )
        snap.files[rel] = data
        snap.total_bytes += len(data)
    return snap


def restore_workspace(root: str | os.PathLike[str], snap: Snapshot) -> dict[str, int]:
    """按快照还原工作区：删除新增文件、恢复被修改/删除的文件。

    返回 ``{"removed": n, "restored": m}``。
    """
    root_path = Path(root)
    removed = 0
    restored = 0
    # 1) 删除快照之外的新增文件（遍历当前工作区）
    if root_path.exists():
        for p in _walk_files(root_path):
            rel = str(p.relative_to(root_path))
            if rel not in snap.files:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
    # 2) 恢复被修改 / 被删除的文件
    for rel, data in snap.files.items():
        p = root_path / rel
        try:
            if p.exists() and p.read_bytes() == data:
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            restored += 1
        except OSError:
            continue
    return {"removed": removed, "restored": restored}


__all__ = [
    "DEFAULT_MAX_BYTES",
    "IGNORED_DIRS",
    "SnapshotTooLargeError",
    "Snapshot",
    "snapshot_workspace",
    "restore_workspace",
]
