"""文件系统数据结构：FsTarget / 意图 / 观测 / 错误。

对应 dsh: packages/fs/fs/、packages/fs/fs-observation-policy/。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Literal


# ---------------------------------------------------------------------------
# FsError（错误码是给模型看的可行动信息）
# ---------------------------------------------------------------------------

class FsError(Exception):
    """文件系统错误。code ∈ {FS_NOT_OBSERVED, FS_NOT_FOUND, FS_VERSION_CONFLICT,
    FS_IS_DIRECTORY, FS_TOO_LARGE, FS_SANDBOX_DENIED}。"""

    def __init__(self, message: str, code: str) -> None:
        """构造文件系统错误（带错误码）。"""
        super().__init__(message)
        self.code = code

    def __repr__(self) -> str:
        """调试表示：带 code。"""
        return f"<FsError code={self.code} message={str(self)!r}>"


# ---------------------------------------------------------------------------
# 目标
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FsTarget:
    absolute_path: str         # 规范化绝对路径
    display_path: str = ""     # 用于展示
    target_key: str = ""       # 观测状态的 key

    def __post_init__(self) -> None:
        """默认补全 target_key 与 display_path。"""
        if not self.target_key:
            object.__setattr__(self, "target_key", self.absolute_path)
        if not self.display_path:
            object.__setattr__(self, "display_path", self.absolute_path)


# ---------------------------------------------------------------------------
# 意图类型（对应 dsh FsWriteIntent / FsEditIntent）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CreateIfAbsent:
    kind: Literal["createIfAbsent"] = "createIfAbsent"


@dataclass(frozen=True)
class ReplaceIfVersion:
    kind: Literal["replaceIfVersion"] = "replaceIfVersion"
    version: str = ""


FsWriteIntent = CreateIfAbsent | ReplaceIfVersion


@dataclass(frozen=True)
class FsEditIntent:
    version: str


# ---------------------------------------------------------------------------
# 观测状态
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Present:
    kind: Literal["present"] = "present"
    version: str = ""


@dataclass(frozen=True)
class Absent:
    kind: Literal["absent"] = "absent"


FsObservation = Present | Absent


# ---------------------------------------------------------------------------
# 结果类型
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReadOptions:
    max_bytes: int = 1_000_000


@dataclass(frozen=True)
class ReadResult:
    content: bytes
    encoding: str = "utf8"


@dataclass(frozen=True)
class WriteResult:
    written: int


@dataclass(frozen=True)
class FsEntry:
    name: str
    is_dir: bool = False
    size: int = 0


@dataclass(frozen=True)
class FsStat:
    size: int = 0
    is_dir: bool = False
    mtime_ns: int = 0


# ---------------------------------------------------------------------------
# 版本（不是纯 mtime：mtime + size + inode 的摘要更稳）
# ---------------------------------------------------------------------------

def version_of(path: str | None = None) -> str:
    """计算文件内容版本（mtime_ns + size + inode 的 sha256 前 16 位）。"""
    if path is None:
        return ""
    st = os.stat(path)
    raw = f"{st.st_mtime_ns}:{st.st_size}:{st.st_ino}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]
