"""工具数据结构：ToolDefinition / ToolRunContext / 决策类型。

对应 dsh: packages/core/tools/src/index.ts 的 ToolDefinition 等。
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

# ---------------------------------------------------------------------------
# ToolOutputDefinition（output 强制：工具必须声明规范输出）
# ---------------------------------------------------------------------------


@dataclass
class ToolOutputDefinition:
    schema: dict[str, Any]
    render: Callable[[Any, Any], list[Any]]       # (args, value) -> list[ContentBlock]


# ---------------------------------------------------------------------------
# 展示视图（简化）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCallView:
    title: str = ""
    status: str = "pending"


@dataclass(frozen=True)
class ToolResultView:
    title: str = ""
    status: str = "done"


# ---------------------------------------------------------------------------
# ToolDefinition
# ---------------------------------------------------------------------------


@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]                   # JSON Schema
    output: ToolOutputDefinition
    execute: Callable[[Any, "ToolRunContext"], Awaitable[Any]]

    # post-execute 之前安装已准备内容
    project_content: Callable[["ToolRunContext", Any], list[Any] | None] | None = None
    # 最后一次纯内容不变量；必须纯、不抛
    finalize_content: Callable[["ToolRunContext", Any], list[Any] | None] | None = None

    # 超时；永不下发模型
    timeout_ms: int | None = None
    # 只有严格返回 True 才并行；抛错/缺省 = 独占
    is_concurrency_safe: Callable[[Any], bool] | None = None

    # 纯函数：流式与重放都能调
    present_call: Callable[[Any], ToolCallView] | None = None
    present_result: Callable[[Any, Any], ToolResultView] | None = None

    def __post_init__(self) -> None:
        """校验：name 必填、output 必填、timeout_ms 必须为正。"""
        if not self.name:
            raise ValueError("ToolDefinition.name is required")
        if self.output is None or getattr(self.output, "render", None) is None:
            raise TypeError(f'tool "{self.name}" must declare output {{ schema, render }}')
        if self.timeout_ms is not None and self.timeout_ms <= 0:
            raise TypeError(f'tool "{self.name}" timeout_ms must be positive')


# ---------------------------------------------------------------------------
# ToolRunContext
# ---------------------------------------------------------------------------


@dataclass
class ToolRunContext:
    """一次工具执行的全部上下文（对应 dsh ToolRunContext / ToolExecution）。"""

    call_id: str
    # 不透明品牌 token：调用者无法伪造执行身份
    token: Any
    agent: Any = None
    signal: Any = None
    # 记录工具自有事件
    append: Callable[[str, Any], None] | None = None
    # 会话/轮次信息（供记录事件用）
    session: Any = None
    turn: int = 0
    step: int = 0
    # 工具可解析服务（fs / sandbox / approval）的上下文
    ctx: Any = None

    # 允许中间件替换 signal
    def with_signal(self, signal: Any) -> "ToolRunContext":
        """返回替换了 signal 的新的 ToolRunContext。"""
        return ToolRunContext(
            call_id=self.call_id, token=self.token, agent=self.agent,
            signal=signal, append=self.append, session=self.session,
            turn=self.turn, step=self.step, ctx=self.ctx,
        )


# ---------------------------------------------------------------------------
# pre-execute 决策（对应 dsh: PreToolDecision = allow | deny | cancel | ask）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Allow:
    kind: Literal["allow"] = "allow"


@dataclass(frozen=True)
class Deny:
    kind: Literal["deny"] = "deny"
    reason: str = ""


@dataclass(frozen=True)
class Cancel:
    kind: Literal["cancel"] = "cancel"
    reason: str = ""


@dataclass(frozen=True)
class Ask:
    kind: Literal["ask"] = "ask"
    reason: str = "approval required"
    subject: str = "command"


PreToolDecision = Allow | Deny | Cancel | Ask


# ---------------------------------------------------------------------------
# 单调守卫（只能 deny 或弃权）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardDeny:
    kind: Literal["deny"] = "deny"
    reason: str = ""


@dataclass(frozen=True)
class GuardAbstain:
    kind: Literal["abstain"] = "abstain"


GuardResult = GuardDeny | GuardAbstain


# ---------------------------------------------------------------------------
# post-execute 结果
# ---------------------------------------------------------------------------


@dataclass
class PostExecuteResult:
    kind: Literal["accept", "block"] = "accept"
    additional_contexts: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class Accept:
    kind: Literal["accept"] = "accept"


@dataclass(frozen=True)
class Block:
    kind: Literal["block"] = "block"


PostExecDecision = Accept | Block


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


def new_execution_token(call_id: str) -> object:
    """生成一次性执行令牌（不透明 symbol 对象）。"""
    return object()


def new_call_id() -> str:
    """生成一个新的 call id。"""
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# 工具结果（规范化后）
# ---------------------------------------------------------------------------


@dataclass
class ToolOutcome:
    """一次工具调用的最终结果（规范化）。"""

    call_id: str
    name: str
    value: Any = None
    content: list[Any] = field(default_factory=list)
    is_error: bool = False
    additional_contexts: list[Any] = field(default_factory=list)
    concludes_turn: bool = False

    def clone(self) -> "ToolOutcome":
        """深拷贝本结果（供调度/记录用）。"""
        return copy.deepcopy(self)
