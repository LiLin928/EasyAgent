"""pyagent.approval — 审批：一个只回答"能否继续"的闸门（fail-closed）。

对应 dsh: packages/interaction/user-approval/。
"""

from .escalation import approve_escalation
from .service import ApprovalService
from .types import (
    ALLOWED_ONCE,
    CANCELLED,
    DEFAULT_PRESETS,
    ESCALATION_LADDER,
    REJECTED,
    UNAVAILABLE,
    VALID_OUTCOMES,
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalPolicy,
    ApprovalRequest,
    PresetSpec,
    assert_escalation_allowed,
    normalize_outcome,
)

__all__ = [
    "ApprovalService",
    "approve_escalation",
    "ApprovalRequest",
    "ApprovalDecision",
    "ApprovalOutcome",
    "ApprovalPolicy",
    "PresetSpec",
    "DEFAULT_PRESETS",
    "ESCALATION_LADDER",
    "assert_escalation_allowed",
    "normalize_outcome",
    "ALLOWED_ONCE",
    "REJECTED",
    "CANCELLED",
    "UNAVAILABLE",
    "VALID_OUTCOMES",
]
