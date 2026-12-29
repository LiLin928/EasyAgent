"""沙箱提权审批（approve_escalation）。

对应 dsh: packages/shell/tool-bash/src/index.ts:218 ``approveBashEscalation``。

三条关键约束（规格 09-approval §8.1）：
1. **阶梯是封闭的**：只能按表提权，不能跳级或反向
2. 执行期校验，绝不写进工具 schema 的枚举
3. **allowed-once 只对这一调用生效** —— 一次同意 ≠ 永久提权
"""

from __future__ import annotations

import uuid
from typing import Any

from .types import (
    ALLOWED_ONCE,
    ESCALATION_LADDER,
    ApprovalRequest,
    assert_escalation_allowed,
)


async def approve_escalation(
    requested_mode: str,
    justification: str,
    exec_: Any,
    standing_policy: str,
) -> str:
    """通过 ctx.approval 解决一次沙箱提权请求（在执行前，原子决策）。

    - 申请当前已是模式 → 免审（直接返回）
    - 阶梯校验（封闭表）→ 越级抛 ValueError
    - 请求审批 → 非 allowed-once 抛 PermissionError
    - 只返回本次调用要用的模式，**不改变会话策略**
    """
    # 申请当前已是 → 无需批准
    if requested_mode == standing_policy:
        return standing_policy

    # 阶梯校验：只能在封闭表内提权
    assert_escalation_allowed(standing_policy, requested_mode)

    ctx = getattr(exec_, "ctx", None)
    approval = None
    if ctx is not None:
        approval = ctx.try_resolve("approval")
    if approval is None and hasattr(exec_, "run_ctx"):
        rctx = exec_.run_ctx
        if getattr(rctx, "ctx", None) is not None:
            approval = rctx.ctx.try_resolve("approval")
    if approval is None:
        raise PermissionError("sandbox escalation was not approved (no approval service)")

    outcome = await approval.request(ApprovalRequest(
        subject="command",
        reason=justification,
        call_id=getattr(exec_, "call_id", None),
        requested_mode=requested_mode,
    ))
    if outcome != ALLOWED_ONCE:
        raise PermissionError("sandbox escalation was not approved")
    # 只对这一次生效，不改变会话策略
    return requested_mode
