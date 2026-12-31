"""Web 运行时：把内核事件接到广播总线；管理当前会话/agent 与审批 pending。

对应 dsh: host 侧的 session-controller / approval controller（简化版）。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .sse import EventBus

logger = logging.getLogger(__name__)

APPROVAL_TIMEOUT_SECONDS = 5 * 60


class WebRuntime:
    """一个 Web 服务的运行时状态。

    - 订阅 ``session/event`` → 转成 ``session`` SSE 事件推给浏览器
    - 注册 ``approval/request`` 应答者 → 推 ``approval`` 事件并等浏览器回答
    - 维护 ``current_session_id`` / ``current_agent``
    """

    def __init__(self, ctx: Any, *, agent_id: str | None = None) -> None:
        """初始化 Web 运行时（事件总线 + 审批 pending + 当前会话）。"""
        self.ctx = ctx
        self.agent_id = agent_id
        self.bus = EventBus()
        # approvalId → Future[outcome]（等待浏览器回答）
        self.pending_approvals: dict[str, asyncio.Future] = {}
        self._session_id: str | None = None
        self._listen()
        # 把 runtime 暴露为可选服务：plan_mode 的文本「确认」路由需要它来 answer_approval
        try:
            self.ctx.provide("web_runtime", self)
        except Exception:  # noqa: BLE001 – 多 WebRuntime 共享同一 ctx 时忽略重复注册
            pass

    # ------------------------------------------------------------------ 多项目路由

    def _project_agent(self, project: str, agent_id: str | None = None) -> Any:
        """按 project 解析 agent（懒加载：首次访问才建）。"""
        projects = self.ctx.try_resolve("projects")
        if projects is None:
            return None
        if projects.get(project) is None:
            return None
        return projects.agent(project, agent_id or "A")

    def project_agent(self, project: str | None = None, agent_id: str | None = None) -> Any:
        """有 project → 项目的 agent（懒加载）；无 project → 旧行为。"""
        if project:
            return self._project_agent(project, agent_id)
        return self.agent(agent_id)

    # ------------------------------------------------------------------ 会话 / agent

    def set_session_id(self, session_id: str) -> None:
        """设置当前会话 id。"""
        self._session_id = session_id

    @property
    def session_id(self) -> str | None:
        """当前会话 id（未设则用 agent_id）。"""
        if self._session_id is not None:
            return self._session_id
        return self.agent_id

    def resolve_id(self, agent_id: str | None = None) -> str | None:
        """解析目标 agent/session id：显式 agent_id 优先，否则当前会话。"""
        if agent_id:
            return agent_id
        return self.session_id

    def agent(self, agent_id: str | None = None, *, project: str | None = None) -> Any:
        """取目标 agent（默认当前会话；有 project 时按项目懒加载）。"""
        if project:
            return self._project_agent(project, agent_id)
        agents = self.ctx.try_resolve("agents")
        if agents is None:
            return None
        sid = self.resolve_id(agent_id)
        if sid is None:
            return None
        return agents.get(sid)

    def session(self, agent_id: str | None = None, *, project: str | None = None) -> Any:
        """取目标会话（默认当前会话；有 project 时取该项目 agent 的会话）。"""
        if project:
            agent = self._project_agent(project, agent_id)
            return getattr(agent, "session", None) if agent is not None else None
        sessions = self.ctx.try_resolve("sessions")
        if sessions is None:
            return None
        sid = self.resolve_id(agent_id)
        if sid is None:
            return None
        return sessions.get(sid)

    def agent_ids(self) -> list[str]:
        """当前已注册的所有 agent id（前端下拉用）。"""
        agents = self.ctx.try_resolve("agents")
        if agents is None:
            return []
        return [getattr(a, "id", None) for a in agents.all()
                if getattr(a, "id", None) is not None]

    # ------------------------------------------------------------------ 事件接线

    def _listen(self) -> None:
        # 先确保事件名已注册（模块 import 时注册到 EventRegistry）
        """接线：session/event → SSE；approval/request → 浏览器往返。"""
        try:
            import pyagent.session.types  # noqa: F401
            import pyagent.approval.types  # noqa: F401
            import pyagent.agent.types  # noqa: F401
        except Exception:  # noqa: BLE001
            pass
        ctx = self.ctx

        def on_session_event(session: Any, event: Any) -> None:
            """把会话事件序列化后推给 SSE 总线（带 session_id，供多 agent 区分）。"""
            try:
                from pyagent.session.persistence import event_to_dict
                payload = {"session_id": getattr(session, "id", None), **event_to_dict(event)}
                self.bus.publish("session", payload)
            except Exception as exc:  # noqa: BLE001
                logger.warning("failed to serialize session event: %s", exc)

        ctx.on("session/event", on_session_event)

        # 流式增量：agent/assistant-stream → SSE 'assistant-chunk'（只推文本/推理增量）
        try:
            from pyagent.llm import ReasoningDelta, TextDelta
        except Exception:  # noqa: BLE001
            ReasoningDelta = TextDelta = None  # type: ignore[assignment]

        def on_assistant_stream(agent: Any, chunk: Any) -> None:
            """把流式 chunk 转成前端消费的 assistant-chunk 事件（带 agent_id）。"""
            aid = getattr(agent, "id", None)
            if TextDelta is not None and isinstance(chunk, TextDelta):
                self.bus.publish("assistant-chunk", {"agent_id": aid, "type": "text", "text": chunk.text})
            elif ReasoningDelta is not None and isinstance(chunk, ReasoningDelta):
                self.bus.publish("assistant-chunk", {"agent_id": aid, "type": "reasoning", "text": chunk.text})

        ctx.on("agent/assistant-stream", on_assistant_stream)

        # 审批请求的应答者：推 SSE 并等浏览器回答
        async def on_approval_request(req: Any, next_: Any) -> Any:
            """审批应答者：把请求推给浏览器并等待回答。"""
            return await self.ask_browser(req)

        ctx.on("approval/request", on_approval_request)

    # ------------------------------------------------------------------ 轨迹数据

    def trace(self, agent_id: str | None = None, *, project: str | None = None) -> dict[str, Any]:
        """当前上下文快照：模型实际会收到的 messages（derive_messages）+ 统计。"""
        sess = self.session(agent_id, project=project)
        if sess is None:
            return {"messages": [], "stats": {"events": 0}}
        from pyagent.session.persistence import _to_jsonable

        msgs = sess.derive_messages()
        out = [{"role": getattr(m, "role", "?"), "content": _to_jsonable(m)}
               for m in msgs]
        return {"messages": out, "stats": {"events": len(sess.log)}}

    async def ask_browser(self, req: Any) -> str:
        """把一个审批请求推给浏览器并等待回答。

        超时 → ``unavailable``（**绝不能是 allowed-once**）。
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        rid = str(getattr(req, "id", ""))
        self.pending_approvals[rid] = fut
        self.bus.publish("approval", {
            "id": rid,
            "subject": getattr(req, "subject", ""),
            "reason": getattr(req, "reason", ""),
            "call_id": getattr(req, "call_id", None),
            "requested_mode": getattr(req, "requested_mode", None),
            "agent_id": getattr(req, "agent_id", None),
            "review_kind": getattr(req, "review_kind", None),
            "plan": getattr(req, "plan", None),
        })
        try:
            return await asyncio.wait_for(fut, timeout=APPROVAL_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return "unavailable"      # 超时必须是 unavailable
        finally:
            self.pending_approvals.pop(rid, None)

    def answer_approval(self, approval_id: str, outcome: str) -> bool:
        """浏览器回答审批：resolve 对应 future。"""
        fut = self.pending_approvals.get(approval_id)
        if fut is None or fut.done():
            return False
        fut.set_result(outcome)
        return True
