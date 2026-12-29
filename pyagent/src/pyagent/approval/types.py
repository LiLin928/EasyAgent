"""审批数据结构：ApprovalRequest / ApprovalDecision / ApprovalOutcome / 权限预设 / 升级阶梯。

对应 dsh: packages/interaction/user-approval/、permission-presets/。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID, uuid4

from pyagent.kernel.events import event_registry

# 封闭四值：只有 allowed-once 放行
ApprovalOutcome = Literal[
    "allowed-once",   # 允许这一次
    "rejected",       # 明确拒绝
    "cancelled",      # 请求被取消
    "unavailable",    # 无人能答 / 应答者出错 / 不合规
]

ApprovalPolicy = Literal["ask", "never"]

ALLOWED_ONCE = "allowed-once"
REJECTED = "rejected"
CANCELLED = "cancelled"
UNAVAILABLE = "unavailable"

VALID_OUTCOMES = frozenset({ALLOWED_ONCE, REJECTED, CANCELLED, UNAVAILABLE})


@dataclass(frozen=True)
class ApprovalRequest:
    """一次审批请求（对应 dsh ApprovalRequest）。"""

    # 主体类型，用于 UI 分类展示
    subject: Literal["command", "file-write", "network", "custom"] = "command"
    # 给人类看的一句话说明
    reason: str = ""
    # 关联的调用 id；**参数不重复携带**（靠 call_id 关联已展示的调用）
    call_id: str | None = None
    # 申请的目标模式（用于提权场景）
    requested_mode: str | None = None
    # 发起方 agent id（多智能体时用于区分弹窗归属）
    agent_id: str | None = None
    # 评审类型（目前只有 "plan"）：非空时前端渲染方案评审面板而不是普通审批弹窗
    review_kind: str | None = None
    # 方案 Markdown（review_kind == "plan" 时携带）
    plan: str | None = None
    # 请求 id（由服务生成）
    id: UUID = field(default_factory=uuid4)

    def __post_init__(self) -> None:
        # 保证 id 一定是 UUID（允许调用方不传）
        """确保 id 一定是 UUID（允许调用方不传）。"""
        if not isinstance(self.id, UUID):
            object.__setattr__(self, "id", uuid4())


@dataclass(frozen=True)
class ApprovalDecision:
    """审批结果记录（对应 dsh ApprovalDecision）。"""

    id: UUID
    outcome: ApprovalOutcome
    # 做出决定的人/系统，用于审计
    decided_by: Literal["human", "policy", "auto"]


def normalize_outcome(answer: Any) -> ApprovalOutcome:
    """把应答者的任何返回值归一化为封闭四值。

    **fail-closed**：None / 未知字符串 / 非字符串 / 其它 → 一律 unavailable。
    （不会让"没应答"变成"同意"。）
    """
    if isinstance(answer, str) and answer in VALID_OUTCOMES:
        return answer  # type: ignore[return-value]
    return UNAVAILABLE


# ---------------------------------------------------------------------------
# 权限预设（两个正交旋钮：sandbox + approval）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PresetSpec:
    sandbox: str
    approval: str
    label: str


DEFAULT_PRESETS: dict[str, PresetSpec] = {
    "default": PresetSpec("workspace-write", "ask", "工作区写入（每次询问）"),
    "full": PresetSpec("danger-full-access", "never", "完全访问（不询问）"),
}


# ---------------------------------------------------------------------------
# 升级阶梯（封闭）
# ---------------------------------------------------------------------------

ESCALATION_LADDER: dict[str, tuple[str, ...]] = {
    "read-only": ("workspace-write", "danger-full-access"),
    "workspace-write": ("danger-full-access",),
    "danger-full-access": (),
}


def assert_escalation_allowed(frm: str, to: str) -> None:
    """校验升级是否在封闭阶梯内；不在则抛 ValueError。"""
    allowed = ESCALATION_LADDER.get(frm, ())
    if to not in allowed:
        raise ValueError(f"cannot escalate from {frm} to {to}")


# ---------------------------------------------------------------------------
# 审计事件注册（只入日志，不进模型上下文）
# ---------------------------------------------------------------------------

event_registry.register("approval/request", ApprovalRequest)
event_registry.register("approval/asked", ApprovalRequest)
event_registry.register("approval/decided", ApprovalDecision)
