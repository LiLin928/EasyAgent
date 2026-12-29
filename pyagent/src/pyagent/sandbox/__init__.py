"""pyagent.sandbox — 沙箱：改写 argv 的同世界文件效果限制。

对应 dsh: packages/sandbox/sandbox/、packages/sandbox/sandbox-local/。
"""

from .backends import (
    BwrapBackend,
    LandlockBackend,
    SandboxBackend,
    bwrap_profile_args,
    landlock_grant_args,
    select_backends,
)
from .service import SandboxPolicyService, SandboxService
from .types import (
    CONFINED_MODES,
    ConfinedArgv,
    SandboxMode,
    SandboxPolicy,
    SandboxUnavailableError,
    canonical_path,
    is_within_roots,
    writable_roots,
)

__all__ = [
    "SandboxBackend",
    "BwrapBackend",
    "LandlockBackend",
    "bwrap_profile_args",
    "landlock_grant_args",
    "select_backends",
    "SandboxService",
    "SandboxPolicyService",
    "ConfinedArgv",
    "SandboxPolicy",
    "SandboxMode",
    "SandboxUnavailableError",
    "canonical_path",
    "is_within_roots",
    "writable_roots",
    "CONFINED_MODES",
]
