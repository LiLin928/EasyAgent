"""PlanModeService —— ``ctx.plan_mode``（计划模式 / `/plan` / 方案评审）。

对应 dsh: packages/plan/plan-mode 的 ``PlanModeController``（简化：无投影子系统，
状态从会话日志的 ``plan/mode`` 事件折叠恢复）。

职责：
- 解析 ``/plan``、``/plan off``、``/plan <message>``（经 ``consume_command``）；
- 读写 ``plan/mode`` 事件（仅记日志、整值替换；空闲立即写入，运行中由
  ``agent/pre-step`` 追加 —— 与 dsh 的 pending 语义一致）；
- ``tools/pre-execute`` 闸门：计划模式激活时拒绝写/执行类工具（只读白名单放行）；
- ``exit_plan_mode`` 工具实现：校验方案 → 经 ``ctx.approval`` 发起方案评审 →
  批准则退出计划模式并返回 ``{approved: True}``，拒绝/取消/不可用则保持激活；
- 系统提示段落文本提供者（``policy_text``）。
"""

from __future__ import annotations

import logging
from typing import Any

from pyagent.llm import TextBlock, UserMessage

from .types import (
    CONFIRM_WORDS,
    DEFAULT_READONLY_TOOLS,
    DEFAULT_SECTION,
    EXIT_TOOL_NAME,
    PLAN_MODE_EVENT,
    PLAN_NOTICE_EVENT,
    REJECT_WORDS,
    REVIEW_KIND,
    PlanModeData,
    PlanNoticeData,
)

logger = logging.getLogger(__name__)


def _first_heading(plan: str) -> str | None:
    """返回方案 Markdown 的第一个一级标题文本（无则 None）。"""
    for line in plan.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            if title:
                return title
    return None


class PlanModeService:
    """计划模式服务（挂在 ``ctx.plan_mode`` 上）。"""

    def __init__(self, ctx: Any, config: dict[str, Any] | None = None) -> None:
        """初始化：保存配置与内存投影（按 session_id 缓存 active 状态）。"""
        self.ctx = ctx
        cfg = config or {}
        self.section: str = str(cfg.get("section") or DEFAULT_SECTION).strip()
        self.enforce: str = str(cfg.get("enforce") or "deny").lower()
        if self.enforce not in ("deny", "ask"):
            self.enforce = "deny"
        readonly = cfg.get("readonly_tools")
        self.readonly_tools: frozenset[str] = (
            frozenset(str(t) for t in readonly) if readonly else DEFAULT_READONLY_TOOLS
        )
        # session_id → 已知活跃状态；None 表示尚未从日志折叠过
        self._active: dict[str, bool] = {}
        # session_id → 待生效目标（仅运行中；由 pre-step 追加）
        self._pending: dict[str, bool] = {}
        # session_id → 最近一次已触发过的评审调用（避免同一步重复挂起）
        self._review: dict[str, dict[str, Any]] = {}
        # session_id → 当前挂起的方案评审请求 id（供「确认」文本路由到 answer_approval）
        self._pending_review_id: dict[str, str] = {}
        # session_id → 已做过兜底提醒的 turn 号（同一 turn 只提醒一次）
        self._nudged_turn: dict[str, int] = {}

    # ------------------------------------------------------------------ 会话辅助

    def _session_of(self, agent: Any) -> Any | None:
        """取 agent 的 session（缺失返回 None）。"""
        return getattr(agent, "session", None) if agent is not None else None

    def _session_id(self, agent: Any) -> str | None:
        """取 agent 的会话 id。"""
        session = self._session_of(agent)
        return getattr(session, "id", None) if session is not None else None

    def state(self, session: Any) -> dict[str, Any]:
        """读当前状态：``{'active': bool, 'pending': bool}``（先折叠日志）。"""
        sid = getattr(session, "id", None)
        if sid is not None and sid in self._active:
            return {"active": self._active[sid], "pending": sid in self._pending}
        return {"active": False, "pending": False}

    def is_active(self, session: Any) -> bool:
        """计划模式是否激活（日志是唯一真源：按日志最后一条 ``plan/mode`` 判断）。"""
        if session is None:
            return False
        return self._fold(session)

    def is_active_for(self, agent: Any) -> bool:
        """按 agent 判断计划模式是否激活。"""
        return self.is_active(self._session_of(agent))

    def active_session_ids(self) -> list[str]:
        """当前处于计划模式的会话 id 列表（诊断/测试用）。"""
        return [sid for sid, active in self._active.items() if active]

    def _fold(self, session: Any) -> bool:
        """从会话日志折叠最近一次 ``plan/mode`` 事件，并缓存结果。"""
        sid = getattr(session, "id", None)
        active = False
        log = getattr(session, "log", None) or []
        for event in reversed(log):
            if getattr(event, "type", None) != PLAN_MODE_EVENT:
                continue
            data = getattr(event, "data", None)
            if isinstance(data, PlanModeData):
                active = bool(data.active)
            elif isinstance(data, dict):
                active = bool(data.get("active", False))
            break
        if sid is not None:
            self._active[sid] = active
        return active

    def _append(self, session: Any, active: bool) -> None:
        """追加 ``plan/mode`` 事件并更新内存投影。"""
        session.append(PLAN_MODE_EVENT, PlanModeData(active=active))
        sid = getattr(session, "id", None)
        if sid is not None:
            self._active[sid] = active

    def _notice(self, session: Any, text: str, kind: str = "info") -> None:
        """追加一条仅给 UI 的提示事件（不进模型历史）。"""
        try:
            session.append(PLAN_NOTICE_EVENT, PlanNoticeData(kind=kind, text=text))
        except Exception as exc:  # noqa: BLE001
            logger.warning("plan notice append failed: %s", exc)

    def _notify_model(self, agent: Any, text: str) -> None:
        """通过 steer 给模型一条下一步通知（不唤醒当前轮之外的状态）。"""
        try:
            agent.steer(UserMessage(content=(TextBlock(text=text),), source="injected"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("plan mode notice to model failed: %s", exc)

    # ------------------------------------------------------------------ 进入 / 退出

    def set_active(self, agent: Any, active: bool) -> str:
        """选择计划模式目标状态。

        返回 ``'committed'``（空闲立即写入）、``'queued'``（运行中，待 pre-step 追加）
        或 ``'noop'``（已是目标状态）。

        - 空闲（``agent.status == 'idle'``）：立即 append ``plan/mode``；
        - 运行中（有 inbox 的真实 Agent）：记 pending，由 ``on_pre_step`` 在下一个被接受步骤前追加。
        """
        session = self._session_of(agent)
        if session is None:
            return "noop"
        current = self.is_active(session)
        if active == current:
            self._pending.pop(getattr(session, "id", None) or "", None)
            return "noop"
        status = getattr(agent, "status", "idle")
        if status == "idle" or getattr(agent, "inbox", None) is None:
            # 空闲（或没有 inbox 的测试替身）：立即追加（没有 in-turn pre-step 会再跑）
            self._append(session, active)
            self._pending.pop(getattr(session, "id", None) or "", None)
            return "committed"
        sid = getattr(session, "id", None) or ""
        self._pending[sid] = active
        return "queued"

    def on_pre_step(self, payload: dict[str, Any], nxt: Any) -> Any:
        """``agent/pre-step`` waterfall：把 pending 的计划模式选择落成事件。

        先调 ``nxt()`` 确认步骤被接纳，再追加 ``plan/mode``（追加失败不阻塞步骤）。
        """
        async def run() -> Any:
            decision = await nxt()
            agent = payload.get("agent")
            session = self._session_of(agent)
            if session is None:
                return decision
            sid = getattr(session, "id", None) or ""
            target = self._pending.get(sid)
            if target is None:
                return decision
            try:
                self._append(session, target)
            except Exception as exc:  # noqa: BLE001
                logger.warning("plan mode append at pre-step failed: %s", exc)
                return decision
            self._pending.pop(sid, None)
            return decision

        return run()

    # ------------------------------------------------------------------ 命令

    def consume_command(self, agent: Any, text: str) -> bool:
        """尝试把用户输入当作 ``/plan`` 命令处理。

        返回 True 表示已消费（调用方不应再把它当普通消息发送）。
        """
        stripped = (text or "").strip()
        if not stripped.startswith("/plan"):
            return False
        rest = stripped[len("/plan"):]
        if rest and not rest[0].isspace():
            # `/planfoo` 不是命令，当普通消息
            return False
        arg = rest.strip()
        session = self._session_of(agent)
        if session is None:
            return False
        if arg in ("off", "exit", "stop"):
            outcome = self.set_active(agent, False)
            if outcome == "queued":
                self._notice(session, "退出计划模式（将在下一步生效）")
            else:
                self._notice(session, "已退出计划模式")
            return True
        if arg:
            outcome = self.set_active(agent, True)
            msg = UserMessage(content=(TextBlock(text=arg),))
            try:
                if getattr(agent, "status", "idle") == "idle":
                    agent.followup(msg)
                else:
                    agent.steer(msg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("plan mode message submit failed: %s", exc)
            if outcome == "queued":
                self._notice(session, "进入计划模式（将在下一步生效）")
            elif outcome == "committed":
                self._notice(session, "已进入计划模式")
            return True
        # 空 `/plan`：只进入计划模式，不产生用户消息
        outcome = self.set_active(agent, True)
        if outcome == "noop":
            self._notice(session, "已在计划模式中")
        elif outcome == "queued":
            self._notice(session, "进入计划模式（将在下一步生效）")
        else:
            self._notice(session, "已进入计划模式")
        return True

    # ------------------------------------------------------------------ 工具闸门

    def guard_tool(self, exec_: Any, nxt: Any) -> Any:
        """``tools/pre-execute`` waterfall：计划模式拒绝写/执行类工具。

        只读工具（``readonly_tools``）与退出工具放行；其余按 ``enforce`` 返回
        ``Deny`` 或 ``Ask``。
        """
        async def run() -> Any:
            run_ctx = getattr(exec_, "run_ctx", None)
            agent = getattr(run_ctx, "agent", None) if run_ctx is not None else None
            session = self._session_of(agent) or getattr(run_ctx, "session", None)
            name = getattr(exec_, "tool_name", "")
            if name == EXIT_TOOL_NAME or not self.is_active(session):
                return await nxt()
            if name in self.readonly_tools:
                return await nxt()
            reason = (
                f"plan mode: tool {name!r} is not allowed while planning; "
                "submit the plan through exit_plan_mode for the user's approval "
                "before changing files or running commands"
            )
            if self.enforce == "ask":
                from pyagent.tools.types import Ask
                return Ask(subject="custom", reason=reason)
            from pyagent.tools.types import Deny
            return Deny(reason=reason)

        return run()

    # ------------------------------------------------------------------ 回合结束兜底

    def _turn_has_exit_call(self, session: Any, turn_no: int) -> bool:
        """本 turn 是否调用过 ``exit_plan_mode``（扫本 turn 的 tool/call 事件）。"""
        for event in getattr(session, "log", None) or []:
            if getattr(event, "type", None) != "tool/call":
                continue
            data = getattr(event, "data", None)
            if getattr(data, "name", None) != EXIT_TOOL_NAME:
                continue
            event_turn = getattr(data, "turn", None)
            if event_turn is None or event_turn == turn_no:
                return True
        return False

    def _needs_nudge(self, session: Any, turn_no: int | None = None) -> bool:
        """计划模式激活、尚未提交过方案评审、且本 turn 尚未提醒过 → True。"""
        sid = getattr(session, "id", None) or ""
        if turn_no is None:
            turn_no = self._current_turn(session)
        if self._nudged_turn.get(sid) == turn_no:
            return False
        if not self.is_active(session):
            return False
        if sid in self._pending_review_id:
            # 评审已经发出、正在等用户回答 —— 不是"没提交"
            return False
        if self._turn_has_exit_call(session, turn_no):
            return False
        # 只要进入计划模式后从未提交过 exit_plan_mode，每个 turn 都该被提醒一次
        return True

    def on_turn_stopping(self, payload: dict[str, Any]) -> None:
        """``agent/turn-stopping``（serial）：计划模式激活但本 turn 未调
        ``exit_plan_mode`` 时，补一条提醒并 steer 一条注入消息让模型补交评审。

        serial 派发只传 payload（没有 next）；同一 turn 只提醒一次；``steer`` 进入
        next-step 队列后 TurnLoop 会继续下一步（见 loop.py 的 ``not self.inbox.next_step``）。
        """
        agent = payload.get("agent")
        session = self._session_of(agent)
        if session is None:
            return
        turn_no = payload.get("turn")
        if turn_no is None:
            turn_no = self._current_turn(session)
        if not self._needs_nudge(session, turn_no):
            return
        sid = getattr(session, "id", None) or ""
        self._nudged_turn[sid] = turn_no
        self._notice(
            session,
            "模型未通过 exit_plan_mode 提交方案评审，已提醒其提交方案。",
        )
        try:
            agent.steer(UserMessage(
                content=(TextBlock(text=(
                    "You have not submitted the plan for review yet. "
                    "Call the exit_plan_mode tool with the complete plan now (it is "
                    "available in your tool list): a Markdown plan starting with a "
                    "'# ' heading, including '## Changes', '## Verification' and "
                    "'## Risks' sections. Do not try to write files or run commands, "
                    "and do not just repeat the plan in text."
                )),),
                source="injected",
            ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("plan mode nudge steer failed: %s", exc)

    @staticmethod
    def _current_turn(session: Any) -> int:
        """最近一个还未结束的 turn 号（取最后一个 turn/start；没有则 0）。"""
        log = getattr(session, "log", None) or []
        for event in reversed(log):
            if getattr(event, "type", None) == "turn/end":
                continue
            if getattr(event, "type", None) == "turn/start":
                data = getattr(event, "data", None)
                turn = getattr(data, "turn", None)
                return int(turn) if turn is not None else 0
            break
        # 最后一个事件不是 turn/start：取最后 turn/start 的 turn 号
        for event in reversed(log):
            if getattr(event, "type", None) == "turn/start":
                data = getattr(event, "data", None)
                turn = getattr(data, "turn", None)
                return int(turn) if turn is not None else 0
        return 0

    # ------------------------------------------------------------------ 评审回答

    def pending_review(self, session: Any) -> dict[str, Any] | None:
        """当前是否有进行中的方案评审（含 approval 请求 id）。"""
        sid = getattr(session, "id", None) or ""
        rid = self._pending_review_id.get(sid)
        if rid is None:
            return None
        review = dict(self._review.get(sid) or {})
        review["request_id"] = rid
        return review

    def confirm_plan_review(self, agent: Any, text: str) -> str | None:
        """用户以文本回答挂在评审：确认类 → ``allowed-once``，拒绝类 → ``rejected``。

        - 无挂起评审 → 返回 None（调用方按普通消息处理 / 或给提示）；
        - 命中确认/拒绝词 → 拒绝（返回 outcome 字符串）并 resolve 挂起的 future；
        - 其它文本 → 返回 None（普通消息）。
        """
        session = self._session_of(agent)
        if session is None:
            return None
        review = self.pending_review(session)
        if review is None:
            return None
        word = (text or "").strip().lower()
        if not word:
            return None
        if word in CONFIRM_WORDS:
            runtime = self.ctx.try_resolve("web_runtime")
            if runtime is not None and runtime.answer_approval(review["request_id"], "allowed-once"):
                return "allowed-once"
            return None
        if word in REJECT_WORDS:
            runtime = self.ctx.try_resolve("web_runtime")
            if runtime is not None and runtime.answer_approval(review["request_id"], "rejected"):
                return "rejected"
            return None
        return None

    def note_plan_notice(self, session: Any, text: str, kind: str = "info") -> None:
        """外部（server）追加一条 plan 提示（公开包装）。"""
        self._notice(session, text, kind)

    # ------------------------------------------------------------------ 退出工具

    def policy_text(self, prompt_ctx: Any) -> str:
        """``plan_policy`` 段落文本：计划模式激活时返回引导文，否则空串。"""
        agent = getattr(prompt_ctx, "agent", None)
        if agent is None:
            return ""
        return self.section if self.is_active_for(agent) else ""

    async def submit_plan(self, args: Any, run_ctx: Any) -> Any:
        """``exit_plan_mode`` 工具实现：提交方案并触发用户评审。"""
        agent = getattr(run_ctx, "agent", None)
        session = self._session_of(agent) or getattr(run_ctx, "session", None)
        if session is None:
            raise RuntimeError(f"{EXIT_TOOL_NAME} requires a calling agent")
        if not self.is_active(session):
            raise RuntimeError(f"{EXIT_TOOL_NAME} is only available in plan mode")
        plan = ""
        if isinstance(args, dict):
            plan = str(args.get("plan") or "")
        if not plan.strip().startswith("# "):
            raise ValueError(
                f"{EXIT_TOOL_NAME} requires a non-empty markdown plan starting with a '# ' heading"
            )
        approval = self.ctx.try_resolve("approval")
        if approval is None:
            raise RuntimeError("no approval channel is available to review the plan; send /plan off to leave plan mode")

        from pyagent.approval.types import ApprovalRequest

        req = ApprovalRequest(
            subject="custom",
            reason="Plan review: approve this plan and leave plan mode?",
            call_id=getattr(run_ctx, "call_id", None),
            agent_id=getattr(agent, "id", None),
            review_kind=REVIEW_KIND,
            plan=plan,
        )
        self._review[getattr(session, "id", None) or ""] = {
            "call_id": getattr(run_ctx, "call_id", None),
            "title": _first_heading(plan) or "Plan",
        }
        self._pending_review_id[getattr(session, "id", None) or ""] = str(req.id)
        try:
            outcome = await approval.request(req, session_id=getattr(session, "id", None))
        except Exception as exc:  # noqa: BLE001
            logger.warning("plan review request failed: %s", exc)
            outcome = "unavailable"
        finally:
            self._review.pop(getattr(session, "id", None) or "", None)
            self._pending_review_id.pop(getattr(session, "id", None) or "", None)

        if outcome == "allowed-once":
            # 批准：退出计划模式。此刻 agent 仍在 running 相位（工具调用中），
            # 若还有下一步，pending 会在下一个 pre-step 落成 plan/mode{active:false}；
            # 同时立即记录一条退出事件，保证后续（即使没有下一步）也是非计划模式。
            try:
                self.set_active(agent, False)
                self._append(session, False)
                self._pending.pop(getattr(session, "id", None) or "", None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("failed to leave plan mode after approval: %s", exc)
            return {"approved": True}
        if outcome == "rejected":
            return {"approved": False, "reason": "rejected"}
        return {"approved": False, "reason": outcome or "unavailable"}

    def last_review(self, session: Any) -> dict[str, Any] | None:
        """当前是否有进行中的方案评审（供测试/诊断）。"""
        sid = getattr(session, "id", None) or ""
        return self._review.get(sid)


__all__ = ["PlanModeService"]
