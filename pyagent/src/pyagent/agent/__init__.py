"""pyagent.agent — 智能体：Agent 协议 + TurnLoop 默认驱动器。

对应 dsh: packages/core/agent/（契约）+ packages/core/agent-loop/（实现）。

**契约与实现分离**（spec 07-agent §2）：
- ``types.py`` 只声明契约（Agent 协议、Phase、事件、决策）。
- 插件只依赖 ``types.py``，绝不依赖 ``loop.py``。
  这样默认循环可替换（MockLoop 实现 Agent 协议即可）。
"""

from .cancel import CancelToken, Cancelled, aborted_cancel_cause, is_abort_cause
from .inbox import Inbox, InboxTarget
from .loop import TurnLoop
from .registry import AgentRegistry, require_initiator

__all__ = [
    "AgentRegistry",
    "require_initiator",
    "Agent",
    "AgentHandle",
    "AgentOptions",
    "AgentStatus",
    "AbortCause",
    "CreateAgentOptions",
    "IdlePhase",
    "MaintenancePhase",
    "RunningPhase",
    "Phase",
    "EnterDecision",
    "RejectDecision",
    "PreStepDecision",
    "RetryAction",
    "REJECT",
    "enter",
    "AgentStatusEvent",
    "AgentInboxEvent",
    "AssistantStreamEvent",
    "CancelToken",
    "Cancelled",
    "aborted_cancel_cause",
    "is_abort_cause",
    "Inbox",
    "InboxTarget",
    "TurnLoop",
]

from .types import (  # noqa: E402
    REJECT,
    AbortCause,
    Agent,
    AgentHandle,
    AgentInboxEvent,
    AgentOptions,
    AgentStatus,
    AgentStatusEvent,
    AssistantStreamEvent,
    CreateAgentOptions,
    EnterDecision,
    IdlePhase,
    MaintenancePhase,
    PreStepDecision,
    RejectDecision,
    RetryAction,
    RunningPhase,
    enter,
)
