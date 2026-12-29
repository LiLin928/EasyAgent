"""pyagent.fs — 文件系统：先读后改 + 版本 CAS。

对应 dsh: packages/fs/fs/、fs-local/、fs-observation-policy/。
"""

from .observation import ObservationPolicy
from .service import FsService, LocalFsService, SandboxFsService
from .types import (
    Absent,
    CreateIfAbsent,
    FsEditIntent,
    FsEntry,
    FsError,
    FsObservation,
    FsStat,
    FsTarget,
    FsWriteIntent,
    Present,
    ReadOptions,
    ReadResult,
    ReplaceIfVersion,
    WriteResult,
    version_of,
)

__all__ = [
    "ObservationPolicy",
    "FsService",
    "LocalFsService",
    "SandboxFsService",
    "FsTarget",
    "FsError",
    "CreateIfAbsent",
    "ReplaceIfVersion",
    "FsWriteIntent",
    "FsEditIntent",
    "Present",
    "Absent",
    "FsObservation",
    "ReadOptions",
    "ReadResult",
    "WriteResult",
    "FsEntry",
    "FsStat",
    "version_of",
]
