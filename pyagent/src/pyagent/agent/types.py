"""Agent 契约：Agent 协议、Phase 三态、选项、事件数据类。

对应 dsh: packages/core/agent/src/types.ts。

**只声明契约，不依赖 loop.py**（ImportRule：插件只依赖 types.py）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Protocol, runtime_checkable

from pyagent.kernel.events import event_registry

# ---------------------------------------------------------------------------
# 状态与目标
# ---------------------------------------------------------------------------

AgentStatus = Literal["idle", "running"]
AbortCause = dict[str, Any]   # {"kind": "user"|"parent"|"hook"|"disposed"|"interrupted"}


@runtime_checkable
class Agent(Protocol):
    """Agent 契约（对应 dsh: packages/core/agent Agent interface）。

    插件只对 ``Agent`` 协议编程；默认实现是 ``loop.TurnLoop``，
    可整体替换（见验收标准 #10）。
    """

    id: str
    options: "AgentOptions"
    session: Any            # Session
    inbox: Any              # Inbox
    status: AgentStatus
    ctx: Any                # Context（agent 作用域）

    def send(self, message: Any, target: str, wakeup: bool) -> None:
        """统一入口：按 target 入队、按 wakeup 决定是否唤醒。"""
        ...
    def followup(self, message: Any) -> None:
        """发一条下一轮消息（next-turn + wakeup）。"""
        ...
    def steer(self, message: Any) -> None:
        """发一条下一步消息（next-step + wakeup）。"""
        ...
    def inject(self, message: Any) -> None:
        """注入下一步消息但不唤醒。"""
        ...
    def cancel(self, cause: Any, *, keep_inbox: bool = False) -> None:
        """取消当前工作（可保留 inbox）。"""
        ...
    async def when_idle(self) -> None:
        """等待 agent 空闲。"""
        ...


# ---------------------------------------------------------------------------
# 选项
# ---------------------------------------------------------------------------


@dataclass
class AgentOptions:
    """Agent 的运行选项。"""

    provider: str = "deepseek"
    model: str = "deepseek-chat"
    max_parallel_tool_calls: int = 4
    max_turns: int = 20


@dataclass
class CreateAgentOptions:
    """创建 agent 的选项（对应 dsh CreateAgentOptions）。"""

    session_id: str
    parent_agent: Any = None
    meta: dict[str, Any] = field(default_factory=dict)
    options: AgentOptions = field(default_factory=AgentOptions)
    setup: Callable[[Any, Any], None] | None = None
    # 子代理血缘（meta 约定键）：parent_session / origin / delegation_depth / is_seeded / cwd
    # fork 用初始事件前缀（子会话从该前缀开始，一次性快照）
    seed: tuple[Any, ...] | None = None


@dataclass
class AgentHandle:
    """创建者持有的句柄：disposer 是能力（只有创建者能拆除）。"""

    agent: Any
    _dispose: Callable[[], Awaitable[None]]

    async def dispose(self) -> None:
        """拆除 agent（disposer 是能力，只有创建者持有）。"""
        await self._dispose()


# ---------------------------------------------------------------------------
# Phase：三态状态机
# ---------------------------------------------------------------------------


@dataclass
class IdlePhase:
    kind: Literal["idle"] = "idle"
    last_turn: int = 0


@dataclass
class MaintenancePhase:
    kind: Literal["maintenance"] = "maintenance"
    abort: Any = None
    last_turn: int = 0
    wake_requested: bool = False


@dataclass
class RunningPhase:
    kind: Literal["running"] = "running"
    abort: Any = None
    turn: int = 0
    step: int = 0
    wake_requested: bool = False


Phase = IdlePhase | MaintenancePhase | RunningPhase


# ---------------------------------------------------------------------------
# pre-step / request 决策（waterfall 事件）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RejectDecision:
    kind: Literal["reject"] = "reject"


@dataclass(frozen=True)
class EnterDecision:
    kind: Literal["enter"] = "enter"
    messages: tuple[Any, ...] = ()
    starts_request_series: bool | None = None


PreStepDecision = RejectDecision | EnterDecision

# 预置决策（为方便）
REJECT = RejectDecision()


def enter(*messages: Any) -> EnterDecision:
    """构造一个 EnterDecision（接纳这些消息）。"""
    return EnterDecision(messages=tuple(messages))


@dataclass(frozen=True)
class RetryAction:
    """agent/request-error 的返回值：kind='retry' 即重试。"""

    kind: Literal["retry"] = "retry"


# ---------------------------------------------------------------------------
# 事件数据（agent/* 都是进程内实时协调，不持久）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentStatusEvent:
    agent: Any
    status: AgentStatus


@dataclass(frozen=True)
class AgentInboxEvent:
    agent: Any
    message: Any = None
    turn: int | None = None


@dataclass(frozen=True)
class AssistantStreamEvent:
    agent: Any
    chunk: Any


# 注册事件名（供 ctx.on / ctx.waterfall 用）
event_registry.register("agent/created", None)
event_registry.register("agent/disposed", None)
event_registry.register("agent/status", AgentStatusEvent)
event_registry.register("agent/inbox/inserted", AgentInboxEvent)
event_registry.register("agent/inbox/claimed", AgentInboxEvent)
event_registry.register("agent/assistant-stream", AssistantStreamEvent)
event_registry.register("agent/pre-step", None)
event_registry.register("agent/request", None)
event_registry.register("agent/request-error", None)
event_registry.register("agent/turn-stopping", None)
