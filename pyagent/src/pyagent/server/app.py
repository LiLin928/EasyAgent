"""FastAPI 应用：HTTP 路由 + SSE + 静态资源。

对应 dsh: host 的 webserver + api gateway（大幅简化）。

路由只是把 HTTP 翻译成 ``ctx.*`` 调用（业务逻辑不在路由里）。
端点（规格 11-web §4.1）：

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | /api/prompt | 发送用户消息（立即返回 202 语义） |
| GET  | /api/events?since= | SSE：会话事件流 |
| GET  | /api/session | 拉取当前会话全量事件 |
| POST | /api/approval/{id} | 回答审批请求 |
| POST | /api/cancel | 取消当前轮次 |
| GET  | / | 静态页面（web/dist） |
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .runtime import WebRuntime
from .sse import format_heartbeat, format_sse

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1_000_000       # 1MB 请求体上限


def create_app(ctx: Any, runtime: WebRuntime | None = None, *,
               web_dist: str | Path | None = None) -> FastAPI:
    """创建 FastAPI 应用（绑定到一个 ctx）。"""
    rt = runtime or WebRuntime(ctx)
    app = FastAPI(title="pyagent")

    def _project_dir_errors() -> tuple[type[BaseException], ...]:
        """项目目录相关的异常类型（懒加载建 agent 失败时可读地返回 409）。"""
        from pyagent.agent_profiles import ProjectDirError

        return (ProjectDirError,)

    # ------------------------------------------------------------------ POST /api/prompt

    @app.post("/api/prompt")
    async def post_prompt(request: Request) -> JSONResponse:
        """POST /api/prompt：把文本作为用户消息入队，立即返回 202。

        body 可带 ``agent``（多智能体时指定 A/B；缺省 = 当前会话）与
        ``project``（多项目：如 ``p1``，缺省 = 旧的单 workspace 行为）。
        """
        body = await _read_json(request)
        text = body.get("text", "")
        project = body.get("project")
        try:
            agent = rt.agent(body.get("agent"), project=project)
        except _project_dir_errors() as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if agent is None:
            return JSONResponse({"error": "no active agent"}, status_code=409)
        # 计划模式命令：/plan、/plan off、/plan <message>（服务端识别，多客户端共用）
        plan_mode = ctx.try_resolve("plan_mode")
        if plan_mode is not None and plan_mode.consume_command(agent, text):
            return JSONResponse({"status": "plan-command"}, status_code=202)
        # 评审回答：存在挂起的方案评审时，文本「确认/批准/…」→ allowed-once
        if plan_mode is not None:
            word = text.strip().lower()
            outcome = plan_mode.confirm_plan_review(agent, text)
            if outcome == "allowed-once":
                return JSONResponse({"status": "plan-approved"}, status_code=202)
            if outcome == "rejected":
                return JSONResponse({"status": "plan-rejected"}, status_code=202)
            session = getattr(agent, "session", None)
            from pyagent.plan.types import CONFIRM_WORDS, REJECT_WORDS
            if (word in CONFIRM_WORDS or word in REJECT_WORDS) and plan_mode.pending_review(session) is None:
                plan_mode.note_plan_notice(
                    session,
                    "当前没有待批准的方案；请让模型调用 exit_plan_mode 提交方案评审。",
                )
                return JSONResponse({"status": "plan-no-review"}, status_code=202)
        from pyagent.llm import TextBlock, UserMessage
        agent.followup(UserMessage(content=(TextBlock(text=text),)))
        # 立即返回"已入队"（202 语义）；回答通过 SSE 推送
        return JSONResponse({"status": "queued"}, status_code=202)

    # ------------------------------------------------------------------ GET /api/agents

    @app.get("/api/agents")
    async def get_agents() -> JSONResponse:
        """GET /api/agents：列出当前已注册的 agent id（多智能体下拉用）。"""
        return JSONResponse({"agents": [{"id": a} for a in rt.agent_ids()]})

    # ------------------------------------------------------------------ 多项目

    @app.get("/api/projects")
    async def get_projects() -> JSONResponse:
        """GET /api/projects：列出已有项目（不创建/不加载 agent）。"""
        svc = ctx.try_resolve("projects")
        if svc is None:
            return JSONResponse({"projects": []})
        return JSONResponse({"projects": [p.to_dict() for p in svc.list()]})

    @app.post("/api/projects")
    async def post_project(request: Request) -> JSONResponse:
        """POST /api/projects：新建项目（body ``{root, name?}``；root 必填）。"""
        svc = ctx.try_resolve("projects")
        if svc is None:
            return JSONResponse({"error": "projects service unavailable"}, status_code=409)
        body = await _read_json(request)
        root = str(body.get("root") or "").strip()
        if not root:
            return JSONResponse({"error": "root is required"}, status_code=400)
        name = str(body.get("name") or "")
        try:
            project = svc.create(root, name)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(project.to_dict(), status_code=201)

    @app.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str) -> JSONResponse:
        """DELETE /api/projects/{id}：删除项目记录（释放其 agent，不删磁盘文件）。"""
        svc = ctx.try_resolve("projects")
        if svc is None:
            return JSONResponse({"error": "projects service unavailable"}, status_code=409)
        ok = svc.remove(project_id)
        return JSONResponse({"ok": ok})

    @app.get("/api/projects/{project_id}/agents")
    async def get_project_agents(project_id: str) -> JSONResponse:
        """GET /api/projects/{id}/agents：该项目已加载的 agent id（不触发懒加载）。"""
        svc = ctx.try_resolve("projects")
        if svc is None:
            return JSONResponse({"agents": []})
        if svc.get(project_id) is None:
            return JSONResponse({"error": "unknown project"}, status_code=404)
        return JSONResponse({"agents": [{"id": a} for a in svc.loaded_agents(project_id)]})

    # ------------------------------------------------------------------ GET /api/subagents

    @app.get("/api/subagents")
    async def get_subagents(agent: str | None = None, project: str | None = None) -> JSONResponse:
        """GET /api/subagents?agent=&project=：返回目标 agent 的直接子级目录（父日志 catalog）。"""
        svc = ctx.try_resolve("subagents")
        if svc is None:
            return JSONResponse({"subagents": []})
        try:
            target = rt.agent(agent, project=project)
        except _project_dir_errors() as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        session = getattr(target, "session", None) if target is not None else None
        if session is None:
            return JSONResponse({"subagents": []})
        rows = svc.list_children(getattr(session, "id", ""))
        agents = ctx.try_resolve("agents")
        out = []
        for entry in rows:
            child = agents.get(entry.id) if agents is not None else None
            status = getattr(child, "status", None) if child is not None else None
            out.append({
                "id": entry.id,
                "label": entry.label,
                "mode": entry.mode,
                "status": status if status in ("running", "inactive") else ("inactive" if child is None else str(status)),
            })
        return JSONResponse({"subagents": out})

    # ------------------------------------------------------------------ GET /api/events (SSE)

    @app.get("/api/events")
    async def get_events(request: Request, since: int = 0):
        """GET /api/events：SSE 事件流（since 之后补基线 + 推增量）。"""
        return StreamingResponse(
            _sse_stream(request, rt, since),
            media_type="text/event-stream",
        )

    # ------------------------------------------------------------------ GET /api/session

    @app.get("/api/session")
    async def get_session(agent: str | None = None, project: str | None = None) -> JSONResponse:
        """GET /api/session?agent=&project=：返回目标会话全部事件（刷新恢复；带 session_id）。"""
        try:
            sess = rt.session(agent, project=project)
        except _project_dir_errors() as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if sess is None:
            return JSONResponse({"events": []})
        from pyagent.session.persistence import event_to_dict
        sid = getattr(sess, "id", None)
        return JSONResponse({"events": [{"session_id": sid, **event_to_dict(e)}
                                         for e in sess.log]})

    # ------------------------------------------------------------------ GET /api/trace

    @app.get("/api/trace")
    async def get_trace(agent: str | None = None, project: str | None = None) -> JSONResponse:
        """GET /api/trace?agent=&project=：目标 agent 的上下文快照（derive_messages）+ 统计。"""
        try:
            return JSONResponse(rt.trace(agent, project=project))
        except _project_dir_errors() as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    # ------------------------------------------------------------------ POST /api/approval/{id}

    @app.post("/api/approval/{approval_id}")
    async def post_approval(approval_id: str, request: Request) -> JSONResponse:
        """POST /api/approval/{id}：把浏览器回答交给 pending future。"""
        body = await _read_json(request)
        outcome = body.get("outcome", "unavailable")
        ok = rt.answer_approval(approval_id, outcome)
        return JSONResponse({"ok": ok})

    # ------------------------------------------------------------------ POST /api/cancel

    @app.post("/api/cancel")
    async def post_cancel(request: Request) -> JSONResponse:
        """POST /api/cancel：取消目标 agent 轮次（body 可带 agent / project）。"""
        body = await _read_json(request)
        try:
            agent = rt.agent(body.get("agent"), project=body.get("project"))
        except _project_dir_errors() as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        if agent is None:
            return JSONResponse({"error": "no active agent"}, status_code=409)
        agent.cancel({"kind": "user"})
        return JSONResponse({"ok": True})

    # ------------------------------------------------------------------ static (GET /)

    @app.get("/")
    async def index():
        """GET /：返回 web/dist/index.html（前端入口）。"""
        dist = Path(web_dist) if web_dist is not None else None
        if dist is not None and (dist / "index.html").exists():
            from fastapi.responses import FileResponse
            return FileResponse(str(dist / "index.html"))
        return JSONResponse({"message": "pyagent web UI not built"}, status_code=200)

    if web_dist is not None:
        dist = Path(web_dist)
        # Vite 构建产物：dist/index.html + dist/assets/*，URL 前缀是 /assets
        # → 必须挂 dist/assets（不是 dist，否则 /assets/x.js → dist/x.js 404）
        assets_dir = dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", _static_app(assets_dir), name="assets")

    # ------------------------------------------------------------------ 404 JSON

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Any) -> JSONResponse:
        """404 处理：返回 JSON。"""
        return JSONResponse({"error": "not found", "path": str(request.url.path)},
                            status_code=404)

    app.state.runtime = rt
    return app


def _static_app(assets_dir: Path):
    """挂载静态资源（web/dist/assets 目录）。"""
    from starlette.staticfiles import StaticFiles
    return StaticFiles(directory=str(assets_dir))


async def _read_json(request: Request) -> dict[str, Any]:
    """读 JSON 请求体（带 1MB 上限）。"""
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise _PayloadTooLarge()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


class _PayloadTooLarge(Exception):
    pass


async def _sse_stream(request: Request, rt: WebRuntime, since: int):
    """SSE 流：先补 since 之后的基线事件，再推增量；每 15s 心跳。"""
    # 1. 先发基线（since 之后的历史事件；带 session_id 供多 agent 过滤）
    sess = rt.session()
    if sess is not None:
        from pyagent.session.persistence import event_to_dict
        sid = getattr(sess, "id", None)
        for ev in sess.log:
            if ev.seq > since:
                yield format_sse("session", {"session_id": sid, **event_to_dict(ev)})

    # 2. 订阅增量
    q = rt.bus.subscribe()
    try:
        while True:
            if await request.is_disconnected():
                break
            try:
                event_name, payload = await asyncio.wait_for(q.get(), timeout=15)
                yield format_sse(event_name, payload)
            except asyncio.TimeoutError:
                yield format_heartbeat()
    finally:
        rt.bus.unsubscribe(q)
