"""子代理（subagent）契约：事件、数据类、错误码、provider 协议。

对应 dsh: packages/subagent/subagent/src/types.ts。

事件分两类：
- 持久事件（非 surface，只记日志、不进模型历史）：``subagent/catalog``（父级）、
  ``subagent/descriptor``（子级）；
- 进程内事件：``subagent/start`` / ``subagent/end`` / ``subagent/provider-added`` /
  ``subagent/provider-removed``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Protocol

from pyagent.kernel.events import event_registry

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

SUBAGENT_CATALOG_EVENT = "subagent/catalog"
SUBAGENT_DESCRIPTOR_EVENT = "subagent/descriptor"
SUBAGENT_START_EVENT = "subagent/start"
SUBAGENT_END_EVENT = "subagent/end"
PROVIDER_ADDED_EVENT = "subagent/provider-added"
PROVIDER_REMOVED_EVENT = "subagent/provider-removed"

DEFAULT_MAX_DEPTH = 1
DEFAULT_MAX_ACTIVE = 8

StopReason = Literal["completed", "aborted", "error", "max_tokens", "refusal"]
Delivery = Literal["parent", "caller"]
CatalogMode = Literal["continuable", "one-shot", "external", "unknown"]

# 错误码（对齐 dsh 的命名；Python 侧统一放 SubagentError.code）
ACTIVATION_LIMIT_REACHED = "ACTIVATION_LIMIT_REACHED"
DEPTH_EXCEEDED = "DEPTH_EXCEEDED"
DUPLICATE_CHILD = "DUPLICATE_CHILD"
DUPLICATE_PROVIDER = "DUPLICATE_PROVIDER"
UNAUTHORIZED = "UNAUTHORIZED"
NOT_CONTINUABLE = "NOT_CONTINUABLE"
UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
PROVIDER_NOT_FOUND = "PROVIDER_NOT_FOUND"
PARENT_MISSING = "PARENT_MISSING"
NO_ACTIVATION = "NO_ACTIVATION"


class SubagentError(Exception):
    """子代理错误（带稳定错误码）。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# 持久事件载荷
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubagentCatalogData:
    """``subagent/catalog``：父级目录里的一个直接子级（仅记日志，非 surface）。"""

    child_id: str
    label: str = ""
    mode: CatalogMode = "continuable"
    created_at: float = 0.0
    provider: str = ""


@dataclass(frozen=True)
class SubagentDescriptorData:
    """``subagent/descriptor``：子级自己的描述（仅记日志，非 surface）。"""

    version: int = 1
    mode: CatalogMode = "continuable"
    provider: str = "spawn"
    label: str = ""
    agent_provider: str = ""
    agent_model: str = ""
    depth: int = 1
    parent_session: str = ""


# ---------------------------------------------------------------------------
# 请求 / 结果 / 激活
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubagentRequest:
    """一次委派的任务描述（交给 provider）。"""

    prompt: str
    label: str = ""
    cwd: str | None = None
    max_depth: int | None = None
    agent_options: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    delivery: Delivery = "parent"


@dataclass(frozen=True)
class ResolvedSubagentRequest:
    """cwd 已解析为绝对路径的请求（provider 侧看到的值）。"""

    prompt: str
    label: str
    cwd: str
    max_depth: int | None = None
    agent_options: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    delivery: Delivery = "parent"
    parent_session: str = ""


@dataclass(frozen=True)
class SubagentResult:
    """子代理执行的终态结果。"""

    output: tuple[dict[str, Any], ...] = ()
    structured: Any = None
    diagnostic: str | None = None
    stop_reason: StopReason = "completed"


@dataclass(frozen=True)
class SubagentRunInfo:
    """进程内 ``subagent/start`` 事件载荷（只观察）。"""

    run_id: str
    provider: str
    child_id: str
    local: bool = True


@dataclass(frozen=True)
class SubagentRunEndInfo:
    """进程内 ``subagent/end`` 事件载荷（只观察），与 start 以 run_id 配对。"""

    run_id: str
    provider: str
    child_id: str
    local: bool = True
    stop_reason: StopReason = "completed"
    last_assistant_message: tuple[dict[str, Any], ...] = ()


@dataclass
class SubagentActivation:
    """一次受管理的执行（管理器拥有生命周期）。"""

    child_id: str
    run_id: str = ""
    parent: Any = None
    provider: str = ""
    delivery: Delivery = "parent"
    result_future: Any = None               # asyncio.Future[SubagentResult]
    dispose: Callable[[], Awaitable[None]] | None = None
    started: bool = False


@dataclass
class SubagentActivationSpec:
    """一次委派的规格（交给 ``ctx.subagents.start_activation``）。"""

    parent: Any
    provider: str = "spawn"
    request: SubagentRequest | None = None
    signal: Any = None
    delivery: Delivery = "parent"
    child_id: str | None = None


# ---------------------------------------------------------------------------
# Provider 协议
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContinuableCreateRequest:
    """创建本地子级前给 provider 的请求（决定全新还是带 seed）。"""

    cwd: str
    session_id: str
    parent: Any = None
    signal: Any = None


class SubagentProvider(Protocol):
    """一个子代理后端（provider）。"""

    name: str
    capabilities: frozenset[str]          # {"agent_options","agent_preset","output_schema","depth_limit"}
    inherits_parent_context: bool

    async def prepare_continuable(self, request: ContinuableCreateRequest) -> dict[str, Any]:
        """本地 provider：返回 {}（全新）或 {"seed": [...]}（父级已完成轮次前缀）。"""
        ...


# ---------------------------------------------------------------------------
# 事件注册（导入本模块即注册）
# ---------------------------------------------------------------------------

event_registry.register(SUBAGENT_CATALOG_EVENT, SubagentCatalogData)
event_registry.register(SUBAGENT_DESCRIPTOR_EVENT, SubagentDescriptorData)
event_registry.register(SUBAGENT_START_EVENT, SubagentRunInfo)
event_registry.register(SUBAGENT_END_EVENT, SubagentRunEndInfo)
event_registry.register(PROVIDER_ADDED_EVENT, None)
event_registry.register(PROVIDER_REMOVED_EVENT, None)

__all__ = [
    "SUBAGENT_CATALOG_EVENT",
    "SUBAGENT_DESCRIPTOR_EVENT",
    "SUBAGENT_START_EVENT",
    "SUBAGENT_END_EVENT",
    "PROVIDER_ADDED_EVENT",
    "PROVIDER_REMOVED_EVENT",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_ACTIVE",
    "StopReason",
    "Delivery",
    "CatalogMode",
    "ACTIVATION_LIMIT_REACHED",
    "DEPTH_EXCEEDED",
    "DUPLICATE_CHILD",
    "DUPLICATE_PROVIDER",
    "UNAUTHORIZED",
    "NOT_CONTINUABLE",
    "UNSUPPORTED_CAPABILITY",
    "PROVIDER_NOT_FOUND",
    "PARENT_MISSING",
    "NO_ACTIVATION",
    "SubagentError",
    "SubagentCatalogData",
    "SubagentDescriptorData",
    "SubagentRequest",
    "ResolvedSubagentRequest",
    "SubagentResult",
    "SubagentRunInfo",
    "SubagentRunEndInfo",
    "SubagentActivation",
    "ContinuableCreateRequest",
    "SubagentProvider",
]
