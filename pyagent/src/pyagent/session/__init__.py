"""pyagent.session — 会话日志：事件溯源的真源。

对应 dsh: packages/core/session/、packages/session/session-persistence-jsonl/。

对外导出：``Session`` / ``SessionEvent`` / ``SessionsService`` / ``SurfaceManager`` 等。
"""

from .errors import (
    SessionCorruptedError,
    SessionFormatError,
    SessionLockedError,
    SessionNotFoundError,
)
from .log import Session
from .persistence import (
    SESSION_FILE,
    JsonlPersistence,
    assert_readable,
    decode_segment,
    encode_segment,
    event_from_dict,
    event_to_dict,
)
from .repair import open_turn_closers
from .service import SessionsService
from .surface import SurfaceManager, derive_event_message
from .types import (
    SESSION_FORMAT_VERSION,
    SURFACE_EVENT_TYPES,
    Aborted,
    AssistantAttemptData,
    AssistantMessageData,
    Blocked,
    Completed,
    Errored,
    MaxTokens,
    SessionEvent,
    StepEndData,
    StepStartData,
    SurfaceReplace,
    SystemMessageData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnEndReason,
    TurnStartData,
    UserMessageData,
)

__all__ = [
    "Session",
    "SessionEvent",
    "SessionsService",
    "SurfaceManager",
    "derive_event_message",
    "SessionFormatError",
    "SessionLockedError",
    "SessionCorruptedError",
    "SessionNotFoundError",
    "JsonlPersistence",
    "SESSION_FILE",
    "encode_segment",
    "decode_segment",
    "event_to_dict",
    "event_from_dict",
    "assert_readable",
    "open_turn_closers",
    "SESSION_FORMAT_VERSION",
    "SURFACE_EVENT_TYPES",
    "TurnStartData",
    "TurnEndData",
    "StepStartData",
    "StepEndData",
    "UserMessageData",
    "SystemMessageData",
    "AssistantMessageData",
    "AssistantAttemptData",
    "ToolCallData",
    "ToolResultData",
    "TurnEndReason",
    "Completed",
    "Blocked",
    "MaxTokens",
    "Aborted",
    "Errored",
    "SurfaceReplace",
]
