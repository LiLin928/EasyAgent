"""会话事件类型：判别式 dataclass + 事件注册。

对应 dsh: packages/core/session/src/types.ts:282 ``SessionEventMap``。

Python 没有 TypeScript 的声明合并，改用运行期 ``event_registry`` 注册
（见 kernel/events.py 的 ``EventRegistry``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pyagent.kernel.events import event_registry

# 只有这四种事件产生模型消息（对应 dsh: SurfaceEventType）
SURFACE_EVENT_TYPES: frozenset[str] = frozenset({
    "system/message",
    "user/message",
    "assistant/message",
    "tool/result",
})

SESSION_FORMAT_VERSION = 1


# ---------------------------------------------------------------------------
# 数据类（SessionEventMap 各成员）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnStartData:
    turn: int


@dataclass(frozen=True)
class TurnEndData:
    turn: int
    reason: Any  # TurnEndReason


@dataclass(frozen=True)
class StepStartData:
    turn: int
    step: int


@dataclass(frozen=True)
class StepEndData:
    turn: int
    step: int


@dataclass(frozen=True)
class UserMessageData:
    message: Any  # UserMessage


@dataclass(frozen=True)
class SystemMessageData:
    turn: int
    step: int
    message: Any  # SystemMessage


@dataclass(frozen=True)
class AssistantMessageData:
    turn: int
    step: int
    message: Any  # AssistantMessage
    stream: list[Any] | None = None  # AssistantStreamRecord 列表


@dataclass(frozen=True)
class AssistantAttemptData:
    turn: int
    step: int
    stream: list[Any]


@dataclass(frozen=True)
class ToolCallData:
    turn: int
    step: int
    call_id: str
    name: str
    arguments: str  # 原始 JSON 字符串


@dataclass(frozen=True)
class ToolResultData:
    turn: int
    step: int
    call_id: str
    content: list[Any]  # ContentBlock 列表
    is_error: bool | None = None


# ---------------------------------------------------------------------------
# 轮次结束原因（TurnEndReason 封闭联合）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Completed:
    kind: Literal["completed"] = "completed"


@dataclass(frozen=True)
class Blocked:
    kind: Literal["blocked"] = "blocked"


@dataclass(frozen=True)
class MaxTokens:
    kind: Literal["max-tokens"] = "max-tokens"


@dataclass(frozen=True)
class Aborted:
    kind: Literal["aborted"] = "aborted"
    reason: Any = None  # AbortCause


@dataclass(frozen=True)
class Errored:
    kind: Literal["error"] = "error"
    error: Any = None  # LlmFailure


TurnEndReason = Completed | Blocked | MaxTokens | Aborted | Errored


# ---------------------------------------------------------------------------
# 事件信封与表面意图
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SurfaceReplace:
    """把表面中 [start_seq, end_seq] 区间替换为当前事件（对应 dsh SurfaceIntent.replace）。"""

    op: Literal["replace"] = "replace"
    start_seq: int = 0
    end_seq: int = 0


# surface_op 取值：None（默认=appended）| "append" | SurfaceReplace
SurfaceIntent = Any  # None | Literal["append"] | SurfaceReplace


@dataclass(frozen=True)
class SessionEvent:
    """一条会话事件（对应 dsh: SessionEvent 判别联合的信封部分）。"""

    type: str
    seq: int
    time: float
    data: Any
    # 不认识的类型能否被跳过；缺省 = 必须拒绝
    ignorable: bool | None = None
    # 只有 surface 事件才有
    surface_op: Any = None  # None | "append" | SurfaceReplace


# ---------------------------------------------------------------------------
# 事件注册（替代 TS 的 declare module 声明合并）
# ---------------------------------------------------------------------------

event_registry.register("turn/start", TurnStartData)
event_registry.register("turn/end", TurnEndData)
event_registry.register("step/start", StepStartData)
event_registry.register("step/end", StepEndData)
event_registry.register("user/message", UserMessageData)
event_registry.register("system/message", SystemMessageData)
event_registry.register("assistant/message", AssistantMessageData)
event_registry.register("assistant/attempt", AssistantAttemptData)
event_registry.register("tool/call", ToolCallData)
event_registry.register("tool/result", ToolResultData)
