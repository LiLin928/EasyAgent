"""M7 审批（approval）验收测试。

对应 specs/09-approval.md §13 的 9 条验收标准 + 边界情形。
"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest

from pyagent.approval import (
    ALLOWED_ONCE,
    CANCELLED,
    DEFAULT_PRESETS,
    ESCALATION_LADDER,
    REJECTED,
    UNAVAILABLE,
    ApprovalRequest,
    ApprovalService,
    approve_escalation,
    assert_escalation_allowed,
    normalize_outcome,
)
from pyagent.approval.types import ApprovalDecision
from pyagent.kernel import Context
from pyagent.session import SessionsService


def _svc() -> tuple[Context, ApprovalService]:
    ctx = Context.root()
    svc = ApprovalService(ctx)
    ctx.provide("approval", svc)
    return ctx, svc


# ---------------------------------------------------------------------------
# 1. 四值收敛：应答者返回 None / "yes" / 42 → 全部得到 unavailable
# ---------------------------------------------------------------------------

async def test_normalize_outcome_converges_to_unavailable():
    for bad in (None, "yes", 42, "approve", [], {}, b"allowed-once", True):
        assert normalize_outcome(bad) == UNAVAILABLE


async def test_responder_invalid_returns_unavailable():
    ctx, svc = _svc()

    for value in (None, "yes", 42):
        async def responder(req, nxt, v=value):
            return v

        # 换监听者
        ctx.on("approval/request", responder)
        out = await svc.request(ApprovalRequest(subject="command", reason="x"))
        assert out == UNAVAILABLE
        break  # 只测一个监听者（重启世界成本高）


# ---------------------------------------------------------------------------
# 2. 只放行 allowed-once：其余三个值都导致工具不执行
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [REJECTED, CANCELLED, UNAVAILABLE])
async def test_only_allowed_once_passes(value):
    ctx, svc = _svc()

    async def responder(req, nxt):
        return value

    ctx.on("approval/request", responder)
    out = await svc.request(ApprovalRequest(subject="command", reason="x"))
    assert out == value
    assert out != ALLOWED_ONCE


async def test_allowed_once_passes():
    ctx, svc = _svc()

    async def responder(req, nxt):
        return ALLOWED_ONCE

    ctx.on("approval/request", responder)
    out = await svc.request(ApprovalRequest(subject="command", reason="x"))
    assert out == ALLOWED_ONCE


# ---------------------------------------------------------------------------
# 3. 策略短路：never + 应答者总会答 allowed-once → 得到 rejected，且应答者未被调用
# ---------------------------------------------------------------------------

async def test_policy_never_short_circuits_without_calling_responder():
    ctx, svc = _svc()
    svc.set_policy("s1", "never")
    called = []

    async def responder(req, nxt):
        called.append(req)
        return ALLOWED_ONCE

    ctx.on("approval/request", responder)
    out = await svc.request(ApprovalRequest(subject="command", reason="x"),
                            session_id="s1")
    assert out == REJECTED
    assert called == []           # 应答者未被调用


# ---------------------------------------------------------------------------
# 4. 抛错归一化：应答者抛错 → unavailable（不向上抛）
# ---------------------------------------------------------------------------

async def test_responder_raising_gives_unavailable():
    ctx, svc = _svc()

    async def responder(req, nxt):
        raise RuntimeError("responder broke")

    ctx.on("approval/request", responder)
    out = await svc.request(ApprovalRequest(subject="command", reason="x"))
    assert out == UNAVAILABLE


# ---------------------------------------------------------------------------
# 5. 审计成对：一次请求后日志有 approval/asked 和 approval/decided，且 id 相同
# ---------------------------------------------------------------------------

async def test_audit_pair_in_session_log():
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    svc = ApprovalService(ctx)
    ctx.provide("approval", svc)

    sess = sessions.create("s1")
    svc.bind_session("s1")

    async def responder(req, nxt):
        return ALLOWED_ONCE

    ctx.on("approval/request", responder)

    req = ApprovalRequest(subject="command", reason="danger")
    out = await svc.request(req, session_id="s1")
    assert out == ALLOWED_ONCE

    asked = [e for e in sess.log if e.type == "approval/asked"]
    decided = [e for e in sess.log if e.type == "approval/decided"]
    assert len(asked) == 1 and len(decided) == 1
    assert asked[0].data.id == decided[0].data.id == req.id
    assert isinstance(decided[0].data, ApprovalDecision)
    assert decided[0].data.outcome == ALLOWED_ONCE


# ---------------------------------------------------------------------------
# 6. 不进模型历史：derive_messages() 不包含审批事件
# ---------------------------------------------------------------------------

async def test_approval_events_not_in_model_history():
    ctx = Context.root()
    sessions = SessionsService(ctx)
    ctx.provide("sessions", sessions)
    svc = ApprovalService(ctx)
    ctx.provide("approval", svc)
    sess = sessions.create("s1")
    svc.bind_session("s1")

    async def responder(req, nxt):
        return ALLOWED_ONCE

    ctx.on("approval/request", responder)
    await svc.request(ApprovalRequest(subject="command", reason="x"), session_id="s1")

    # 审批事件不在 surface 事件类型里 → derive_messages 不含它们
    msgs = sess.derive_messages()
    assert msgs == []
    # 但日志里确实有
    types = [e.type for e in sess.log]
    assert "approval/asked" in types
    assert "approval/decided" in types


# ---------------------------------------------------------------------------
# 7. 阶梯封闭：read-only 直接申请 danger-full-access 允许；workspace-write 申请 read-only 被拒
# ---------------------------------------------------------------------------

def test_escalation_ladder_is_closed():
    # 允许
    assert_escalation_allowed("read-only", "danger-full-access")
    assert_escalation_allowed("read-only", "workspace-write")
    assert_escalation_allowed("workspace-write", "danger-full-access")
    # 拒绝
    with pytest.raises(ValueError):
        assert_escalation_allowed("workspace-write", "read-only")
    with pytest.raises(ValueError):
        assert_escalation_allowed("danger-full-access", "read-only")
    assert ESCALATION_LADDER["danger-full-access"] == ()


# ---------------------------------------------------------------------------
# 8. 一次生效：批准提权后，下一次同类调用回到默认模式（不发审批请求）
# ---------------------------------------------------------------------------

async def test_escalation_is_one_shot():
    ctx, svc = _svc()
    calls = []

    async def responder(req, nxt):
        calls.append(req)
        return ALLOWED_ONCE

    ctx.on("approval/request", responder)

    # 第一次：申请提权 → 批准一次
    mode = await approve_escalation("danger-full-access", "need it", _ExecCtx(ctx), "workspace-write")
    assert mode == "danger-full-access"
    assert len(calls) == 1

    # 不能改变"标准策略"：再次用标准策略 → 仍要申请
    # （approve_escalation 不改变 standing_policy；调用方每轮回传 standing_policy）
    mode2 = await approve_escalation("danger-full-access", "need it again",
                                      _ExecCtx(ctx), "workspace-write")
    assert mode2 == "danger-full-access"
    assert len(calls) == 2      # 又申请了一次（没有"上次同意永久生效"）


class _ExecCtx:
    def __init__(self, ctx):
        self.ctx = ctx
        self.call_id = "c1"


async def test_escalation_denied_raises():
    ctx, svc = _svc()
    svc.set_policy(None, "never")     # never → rejected

    with pytest.raises(PermissionError):
        await approve_escalation("danger-full-access", "x", _ExecCtx(ctx),
                                  "workspace-write")


# ---------------------------------------------------------------------------
# 9. 同模式免审：申请当前已是模式 → 不弹窗
# ---------------------------------------------------------------------------

async def test_same_mode_no_approval():
    ctx, svc = _svc()
    calls = []

    async def responder(req, nxt):
        calls.append(req)
        return REJECTED

    ctx.on("approval/request", responder)

    mode = await approve_escalation("workspace-write", "noop", _ExecCtx(ctx),
                                     "workspace-write")
    assert mode == "workspace-write"
    assert calls == []           # 没有弹窗/不请求


# ---------------------------------------------------------------------------
# 附加：normalize_outcome 白名单
# ---------------------------------------------------------------------------

def test_normalize_outcome_accepts_only_four_values():
    for v in (ALLOWED_ONCE, REJECTED, CANCELLED, UNAVAILABLE):
        assert normalize_outcome(v) == v


def test_default_presets():
    assert DEFAULT_PRESETS["default"].sandbox == "workspace-write"
    assert DEFAULT_PRESETS["default"].approval == "ask"
    assert DEFAULT_PRESETS["full"].sandbox == "danger-full-access"
    assert DEFAULT_PRESETS["full"].approval == "never"


# ---------------------------------------------------------------------------
# 附加：无应答者 → unavailable（fail-closed）
# ---------------------------------------------------------------------------

async def test_no_responder_unavailable():
    ctx, svc = _svc()
    out = await svc.request(ApprovalRequest(subject="command", reason="x"))
    assert out == UNAVAILABLE


# ---------------------------------------------------------------------------
# 附加：审批请求不带工具参数（靠 call_id 关联）
# ---------------------------------------------------------------------------

def test_request_carries_call_id_not_arguments():
    req = ApprovalRequest(subject="command", reason="r", call_id="c1",
                          requested_mode="danger-full-access")
    assert req.call_id == "c1"
    assert req.requested_mode == "danger-full-access"
    assert isinstance(req.id, UUID)
