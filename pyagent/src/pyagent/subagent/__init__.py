"""pyagent.subagent — 子代理（subagent）：委派 / 控制 / 血缘 / 摘要回传。

对应 dsh: packages/subagent（简化：进程内 spawn / fork）。
"""

from .service import SubagentService
from .types import (
    ACTIVATION_LIMIT_REACHED,
    DEFAULT_MAX_ACTIVE,
    DEFAULT_MAX_DEPTH,
    DEPTH_EXCEEDED,
    DUPLICATE_CHILD,
    DUPLICATE_PROVIDER,
    NOT_CONTINUABLE,
    PROVIDER_ADDED_EVENT,
    PROVIDER_REMOVED_EVENT,
    SUBAGENT_CATALOG_EVENT,
    SUBAGENT_DESCRIPTOR_EVENT,
    SUBAGENT_END_EVENT,
    SUBAGENT_START_EVENT,
    UNAUTHORIZED,
    UNSUPPORTED_CAPABILITY,
    SubagentActivation,
    SubagentActivationSpec,
    SubagentCatalogData,
    SubagentDescriptorData,
    SubagentError,
    SubagentRequest,
    SubagentResult,
)

__all__ = [
    "SubagentService",
    "SubagentError",
    "SubagentActivation",
    "SubagentActivationSpec",
    "SubagentRequest",
    "SubagentResult",
    "SubagentCatalogData",
    "SubagentDescriptorData",
    "SUBAGENT_CATALOG_EVENT",
    "SUBAGENT_DESCRIPTOR_EVENT",
    "SUBAGENT_START_EVENT",
    "SUBAGENT_END_EVENT",
    "PROVIDER_ADDED_EVENT",
    "PROVIDER_REMOVED_EVENT",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_ACTIVE",
    "ACTIVATION_LIMIT_REACHED",
    "DEPTH_EXCEEDED",
    "DUPLICATE_CHILD",
    "DUPLICATE_PROVIDER",
    "UNAUTHORIZED",
    "NOT_CONTINUABLE",
    "UNSUPPORTED_CAPABILITY",
]
