"""ApprovalService —— ``ctx.approval``。

对应 dsh: packages/interaction/user-approval/。

**一个只回答"是/否/取消了/没人能答"的闸门**：
- 结果封闭四值（allowed-once | rejected | cancelled | unavailable）
- **只有 allowed-once 放行**
- 会话级策略 ask/never；`never` 在服务内部短路（不进入 waterfall）
- 审计事件 approval/asked + approval/decided 成对（非 surface，不进模型历史）
- 永不抛错 —— 任何异常归一化为 unavailable
"""

from __future__ import annotations

import logging
from typing import Any

from .types import (
    ALLOWED_ONCE,
    CANCELLED,
    REJECTED,
    UNAVAILABLE,
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalPolicy,
    ApprovalRequest,
    normalize_outcome,
)

logger = logging.getLogger(__name__)


class ApprovalService:
    """审批服务（挂在 ``ctx.approval`` 上）。"""

    def __init__(self, ctx: Any) -> None:
        """初始化审批服务（策略表 + 当前会话）。"""
        self.ctx = ctx
        # 会话级策略：session_id → policy（ask | never）；缺省 ask
        self._policy: dict[str, str] = {}
        # 当前会话（未显式传入 session_id 时的默认）
        self._current_session: str | None = None
        self._default_policy: ApprovalPolicy = "ask"

    # ------------------------------------------------------------------ 策略

    def set_policy(self, session_id: str | None, policy: ApprovalPolicy) -> None:
        """设置会话级策略（ask / never）。"""
        if session_id is None:
            self._default_policy = policy
        else:
            self._policy[session_id] = policy

    def get_policy(self, session_id: str | None = None) -> ApprovalPolicy:
        """取会话级策略（ask / never），缺省 ask。"""
        key = session_id if session_id is not None else self._current_session
        if key is not None and key in self._policy:
            return self._policy[key]  # type: ignore[return-value]
        return self._default_policy

    # ------------------------------------------------------------------ 主入口

    async def request(self, req: ApprovalRequest,
                      session_id: str | None = None) -> ApprovalOutcome:
        """问"这个动作能否继续"。

        永不抛错 —— 任何异常都归一化为 ``unavailable``。
        """
        # 1. 记录 asked（只入日志，不进模型上下文）
        self._audit("approval/asked", req, session_id)

        # 2. 会话级策略短路：never 在**服务内部**返回 rejected（不进 waterfall）
        policy = self.get_policy(session_id)
        if policy == "never":
            self._audit("approval/decided",
                        ApprovalDecision(req.id, REJECTED, "policy"), session_id)
            return REJECTED

        # 3. 问应答者（waterfall）；抛错/无应答 → unavailable
        outcome: ApprovalOutcome = UNAVAILABLE
        try:
            answer = await self._run_waterfall(req)
            outcome = normalize_outcome(answer)
        except Exception as exc:  # noqa: BLE001
            logger.warning("approval request failed: %s", exc)
            outcome = UNAVAILABLE

        # 4. 记录 decided
        decided_by = "human" if outcome != UNAVAILABLE else "policy"
        self._audit("approval/decided",
                    ApprovalDecision(req.id, outcome, decided_by), session_id)
        return outcome

    async def _run_waterfall(self, req: ApprovalRequest) -> Any:
        """跑 approval/request waterfall；监听者收到 (req, next)。"""
        events = self.ctx.events
        listeners = events.listeners_of("approval/request")
        index = -1

        async def nxt() -> Any:
            """waterfall 的 next 链：依次调用应答者，无应答者返回 None。"""
            nonlocal index
            index += 1
            if index < len(listeners):
                cb = listeners[index]
                result = cb(req, nxt)
                if hasattr(result, "__await__"):
                    result = await result
                return result
            return None      # 无监听者 → None → normalize → unavailable

        return await nxt()

    # ------------------------------------------------------------------ 审计

    def _audit(self, type_: str, data: Any, session_id: str | None = None) -> None:
        """写审计事件（只入日志、不进模型上下文）。

        审计失败不阻断业务，但要 log error（规格 §11 最后一条）。
        有 session 时写进 session；否则 emit 事件给调度者/订阅者。
        ``session_id``：本次请求所属会话（优先于 bind_session 的默认绑定）。
        """
        session = self.ctx.try_resolve("sessions")
        current_id = session_id if session_id is not None else self._current_session
        if session is not None:
            try:
                if current_id is not None:
                    sess = session.get(current_id)
                    if sess is not None:
                        sess.append(type_, data)
                else:
                    # 没有当前会话：遍历... 不写（由调用方传 session_id）
                    pass
            except Exception:  # noqa: BLE001
                logger.error("approval audit append failed (%s)", type_, exc_info=True)
        try:
            self.ctx.emit(type_, data)
        except Exception:  # noqa: BLE001
            logger.error("approval audit emit failed (%s)", type_, exc_info=True)

    def bind_session(self, session_id: str) -> None:
        """把后续默认审计绑定到某个 session_id。"""
        self._current_session = session_id

    # ------------------------------------------------------------------ 便利

    async def ask(self, subject: str = "command", reason: str = "",
                  *, call_id: str | None = None,
                  requested_mode: str | None = None) -> ApprovalOutcome:
        """构造 ApprovalRequest 并请求。"""
        return await self.request(ApprovalRequest(
            subject=subject, reason=reason, call_id=call_id,
            requested_mode=requested_mode,
        ))
