"""多项目（projects）测试：自增 id、懒加载、恢复、项目间写隔离。

覆盖：
- ``ProjectService.create`` 自增 id（p1/p2…），同路径复用；
- 持久化到 ``projects.json``，重建服务后 ``list()`` 恢复；
- 懒加载：``list()`` 不创建 agent；首次 ``handle()`` 才建；
- 每个项目各自一个 A（session_id = ``p1/A``），互不冲突；
- 项目间写隔离：p1 的 A 写 p2 目录被拒；
- 会话恢复：磁盘已有 JSONL 时，重启后懒加载会话能读到历史。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from pyagent.agent import (
    AgentHandle,
    AgentOptions,
    AgentRegistry,
    CreateAgentOptions,
    TurnLoop,
)
from pyagent.agent_profiles import build_agent, build_project
from pyagent.approval import ApprovalService
from pyagent.kernel import Context
from pyagent.llm import (
    Finish,
    LlmAdapter,
    LlmService,
    StreamOptions,
    TextBlock,
    TextDelta,
    UserMessage,
)
from pyagent.projects import Project, ProjectService
from pyagent.prompt import SystemPromptService
from pyagent.session import SessionsService
from pyagent.tools import ToolsService
from pyagent.tools.builtin import register_builtin_tools


class ScriptedAdapter(LlmAdapter):
    providers = ("mock",)

    def __init__(self, script: list[list[Any]] | None = None) -> None:
        self.script = list(script or [])
        self.calls = 0

    async def stream(self, options: StreamOptions):
        if self.calls < len(self.script):
            chunks = self.script[self.calls]
        else:
            chunks = [TextDelta(index=0, text="ok"), Finish(reason="stop")]
        self.calls += 1
        for c in chunks:
            yield c


def _mock_profiles():
    """测试用档案：provider=mock（世界只注册 mock 适配器）。"""
    from dataclasses import replace

    from pyagent.agent_profiles import PROFILES

    return tuple(replace(p, provider="mock") for p in PROFILES)


def _world(script=None, *, store: Path | None = None, sessions_root: Path | None = None,
           mock_profiles: bool = True):
    """装配带真实 TurnLoop 工厂 + ProjectService 的最小世界。"""
    ctx = Context.root()
    sessions = SessionsService(ctx, root=sessions_root) if sessions_root is not None else SessionsService(ctx)
    ctx.provide("sessions", sessions)
    llm = LlmService(ctx)
    ctx.provide("llm", llm)
    adapter = ScriptedAdapter(script)
    llm.register_adapter(("mock",), adapter)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    register_builtin_tools(tools)
    sp = SystemPromptService(ctx)
    ctx.provide("system_prompt", sp)
    approval = ApprovalService(ctx)
    ctx.provide("approval", approval)
    agents = AgentRegistry(ctx)
    ctx.provide("agents", agents)

    def factory(o: CreateAgentOptions, owner_ctx: Any) -> AgentHandle:
        # 与真实 AgentPlugin.factory 一致：内存无 → 磁盘恢复 → 新建
        s = sessions.get(o.session_id)
        if s is None:
            try:
                s = sessions.open(o.session_id)
            except FileNotFoundError:
                s = sessions.create(o.session_id)
        loop = TurnLoop(ctx, o, ctx)
        loop.attach_session(s)

        async def dispose() -> None:
            loop._disposed = True
            try:
                if loop.phase.kind == "running" and loop.phase.abort is not None:
                    loop.phase.abort.cancel({"kind": "disposed"})
            except Exception:  # noqa: BLE001
                pass
            try:
                await loop.ctx.fiber.unload()
            except Exception:  # noqa: BLE001
                pass
            agents.remove(o.session_id)

        return AgentHandle(agent=loop, _dispose=dispose)

    agents.set_factory(factory)
    store = store or (Path(tempfile_dir()) / "projects.json")
    svc = ProjectService(ctx, store_path=store,
                         profiles=_mock_profiles() if mock_profiles else None)
    ctx.provide("projects", svc)
    return ctx, sessions, tools, sp, approval, agents, svc


def tempfile_dir() -> str:
    import tempfile

    return tempfile.mkdtemp(prefix="pyagent-projects-")


# ---------------------------------------------------------------------------
# 自增 id / 持久化
# ---------------------------------------------------------------------------


def test_create_assigns_incrementing_ids_and_persists(tmp_path):
    store = tmp_path / "projects.json"
    ctx, *_ , svc = _world(store=store)
    p1 = svc.create(tmp_path / "a")
    p2 = svc.create(tmp_path / "b")
    assert p1.id == "p1" and p2.id == "p2"
    assert Path(p1.root) == (tmp_path / "a").resolve()
    # 同路径再建 → 返回已有项目
    again = svc.create(tmp_path / "a")
    assert again.id == "p1"

    # 重建服务 → 从 projects.json 恢复
    svc2 = ProjectService(ctx, store_path=store)
    ids = [p.id for p in svc2.list()]
    assert ids == ["p1", "p2"]
    assert svc2.get("p1").root == p1.root


def test_list_does_not_create_agents_lazily(tmp_path):
    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    svc.create(tmp_path / "a")
    # list() 不创建 agent
    assert agents.all() == []
    assert svc.loaded_agents("p1") == []
    # 首次 handle 才建
    h = svc.handle("p1", "A")
    assert h.agent.id == "p1/A"
    assert svc.loaded_agents("p1") == ["A"]
    assert agents.get("p1/A") is h.agent
    # 再次取 → 同一个 agent（缓存）
    assert svc.handle("p1", "A") is h


def test_project_agent_cwd_is_inside_project(tmp_path):
    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    svc.create(tmp_path / "a")
    a = svc.agent("p1", "A")
    cwd = Path(a.meta["cwd"])
    # 输入什么路径就是什么路径：cwd == 项目 root（不再拼 A/B 子目录）
    assert cwd == (tmp_path / "a").resolve()
    assert not (tmp_path / "a" / "A").exists()
    assert a.meta.get("project") == "p1"
    assert a.meta.get("role") == "A"


def test_two_projects_same_profile_do_not_conflict(tmp_path):
    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    svc.create(tmp_path / "a")
    svc.create(tmp_path / "b")
    a1 = svc.agent("p1", "A")
    a2 = svc.agent("p2", "A")
    assert a1.id == "p1/A" and a2.id == "p2/A"
    assert a1 is not a2
    assert a1.session is not a2.session


# ---------------------------------------------------------------------------
# 项目间写隔离
# ---------------------------------------------------------------------------


async def test_project_a_cannot_write_other_project(tmp_path):
    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    svc.create(tmp_path / "a")
    svc.create(tmp_path / "b")
    # 给 A 一个带 sandbox 策略的 fs（用完整 SandboxFsService）
    from pyagent.fs.plugin import FsPlugin
    from pyagent.sandbox.service import SandboxPolicyService

    sp_svc = SandboxPolicyService(ctx, default_mode="workspace-write")
    ctx.provide("sandbox_policy", sp_svc)
    FsPlugin().apply(ctx, {"sandbox": True})

    a = svc.agent("p1", "A")
    # 写自己项目：允许
    own = Path(a.meta["cwd"]) / "ok.txt"
    out = await tools.execute("write_file", {"path": str(own), "content": "hi"}, agent=a, session=a.session)
    assert out.is_error is False and own.exists()
    # 写另一个项目：拒绝（另一个项目的 root 是 tmp_path/"b"）
    other = tmp_path / "b" / "bad.txt"
    out2 = await tools.execute("write_file", {"path": str(other), "content": "x"}, agent=a, session=a.session)
    assert out2.is_error is True
    assert not other.exists()


# ---------------------------------------------------------------------------
# 会话恢复
# ---------------------------------------------------------------------------


async def test_session_restored_from_disk_on_lazy_load(tmp_path):
    root = tmp_path / "sessions"
    store = tmp_path / "projects.json"
    # 第一次：建项目、给 p1/A 发一条消息并落盘
    ctx, sessions, tools, sp, approval, agents, svc = _world(
        [[TextDelta(index=0, text="hi"), Finish(reason="stop")]],
        store=store, sessions_root=root,
    )
    svc.create(tmp_path / "a")
    a = svc.agent("p1", "A")
    a.followup(__import__("pyagent.llm", fromlist=["UserMessage"]).UserMessage(
        content=(__import__("pyagent.llm", fromlist=["TextBlock"]).TextBlock(text="你好"),)))
    await asyncio.sleep(0.3)
    assert any(e.type == "user/message" for e in a.session.log)
    sessions.flush_all()

    # 第二次：新 ctx（模拟重启），从 projects.json 恢复项目，懒加载时从磁盘恢复会话
    ctx2, sessions2, tools2, sp2, approval2, agents2, svc2 = _world(
        store=store, sessions_root=root,
    )
    assert [p.id for p in svc2.list()] == ["p1"]
    a2 = svc2.agent("p1", "A")
    assert a2.id == "p1/A"
    assert any(e.type == "user/message" for e in a2.session.log), "session history should be restored from disk"


# ---------------------------------------------------------------------------
# M4：并行执行 + 越界写 + HTTP 路由
# ---------------------------------------------------------------------------


async def test_two_projects_run_in_parallel(tmp_path):
    """两个项目的 A 同时跑任务，互不阻塞（各自 TurnLoop）。"""
    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    svc.create(tmp_path / "a")
    svc.create(tmp_path / "b")
    a1 = svc.agent("p1", "A")
    a2 = svc.agent("p2", "A")
    a1.followup(UserMessage(content=(TextBlock(text="from p1"),)))
    a2.followup(UserMessage(content=(TextBlock(text="from p2"),)))
    await asyncio.sleep(0.4)
    texts1 = [e.type for e in a1.session.log]
    texts2 = [e.type for e in a2.session.log]
    assert "user/message" in texts1 and "user/message" in texts2
    # 两条会话各自独立（user 消息文本不同）
    from pyagent.session.types import UserMessageData
    m1 = [e.data.message for e in a1.session.log if e.type == "user/message"][0]
    m2 = [e.data.message for e in a2.session.log if e.type == "user/message"][0]
    t1 = "".join(b.text for b in m1.content if getattr(b, "type", "") == "text")
    t2 = "".join(b.text for b in m2.content if getattr(b, "type", "") == "text")
    assert "from p1" in t1 and "from p2" in t2


def test_project_http_routes(tmp_path):
    """GET/POST /api/projects + project 参数路由（用最小 app，不跑 LLM）。"""
    from fastapi.testclient import TestClient

    from pyagent.server.app import create_app
    from pyagent.server.runtime import WebRuntime

    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    rt = WebRuntime(ctx, agent_id="p1/A")
    app = create_app(ctx, rt)
    client = TestClient(app)

    # 初始无项目
    assert client.get("/api/projects").json()["projects"] == []
    # 创建项目（root 必填）
    r = client.post("/api/projects", json={"root": str(tmp_path / "a"), "name": "alpha"})
    assert r.status_code == 201
    assert r.json()["id"] == "p1"
    r2 = client.post("/api/projects", json={"root": str(tmp_path / "b")})
    assert r2.json()["id"] == "p2"
    assert [p["id"] for p in client.get("/api/projects").json()["projects"]] == ["p1", "p2"]
    # root 缺失 → 400
    assert client.post("/api/projects", json={}).status_code == 400
    # 懒加载：GET /api/projects 不创建 agent
    assert client.get("/api/projects").json()["projects"]
    assert svc.loaded_agents("p1") == []
    # 项目 agent 列表
    assert client.get("/api/projects/p1/agents").json()["agents"] == []
    # prompt 带 project → 懒加载建 p1/A 并投递
    body = client.post("/api/prompt", json={"text": "hello", "project": "p1", "agent": "A"})
    assert body.status_code == 202
    assert svc.loaded_agents("p1") == ["A"]
    # session 带 project
    r3 = client.get("/api/session?project=p1&agent=A")
    assert r3.status_code == 200
    # 未知 project → 409
    assert client.post("/api/prompt", json={"text": "x", "project": "nope"}).status_code == 409


# ---------------------------------------------------------------------------
# 目录创建健壮性（ProjectDirError / 预建 A/B / 409 可读错误）
# ---------------------------------------------------------------------------


def test_create_auto_creates_root_and_agent_dirs(tmp_path):
    """root 不存在时自动创建；不再往下建 A/B 子目录（输入什么路径就是什么路径）。"""
    from pyagent.agent_profiles import ensure_dir, ProjectDirError
    from pyagent.projects import ProjectService

    root = tmp_path / "newproj" / "sub"
    assert not root.exists()
    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    project = svc.create(root)
    assert root.is_dir()
    assert not (root / "A").exists()
    assert not (root / "B").exists()
    assert project.id == "p1"
    # 懒加载 A 时 cwd 就是这个 root（不新建 A 子目录）
    a = svc.agent(project.id, "A")
    assert Path(a.meta["cwd"]) == root.resolve()
    assert not (root / "A").exists()


def test_ensure_dir_errors_on_file_path(tmp_path):
    """root 是普通文件时 → ProjectDirError（可读），不裸抛。"""
    from pyagent.agent_profiles import ensure_dir, ProjectDirError

    f = tmp_path / "notadir.txt"
    f.write_text("x", encoding="utf-8")
    try:
        ensure_dir(f)
    except ProjectDirError as exc:
        assert "不是目录" in str(exc) or "目录" in str(exc)
    else:
        raise AssertionError("expected ProjectDirError")


def test_create_project_root_is_file_returns_400(tmp_path):
    """POST /api/projects 给一个文件作为 root → 400 + 可读错误。"""
    from fastapi.testclient import TestClient

    from pyagent.server.app import create_app
    from pyagent.server.runtime import WebRuntime

    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    rt = WebRuntime(ctx, agent_id="p1/A")
    app = create_app(ctx, rt)
    client = TestClient(app)

    f = tmp_path / "afile.txt"
    f.write_text("x", encoding="utf-8")
    r = client.post("/api/projects", json={"root": str(f)})
    assert r.status_code == 400
    assert r.json().get("error")


def test_lazy_load_failure_returns_409_and_retries(tmp_path, monkeypatch):
    """懒加载建 agent 失败 → /api/prompt 返回 409 + {error}；恢复后可重试成功。"""
    from fastapi.testclient import TestClient

    from pyagent.agent_profiles import ProjectDirError
    from pyagent.server.app import create_app
    from pyagent.server.runtime import WebRuntime

    store = tmp_path / "projects.json"
    ctx, sessions, tools, sp, approval, agents, svc = _world(store=store)
    svc.create(tmp_path / "a")
    rt = WebRuntime(ctx, agent_id="p1/A")
    app = create_app(ctx, rt)
    client = TestClient(app)

    # 让第一次 build_agent 失败（projects 模块在导入时绑定了 build_agent，需 patch 它）
    state = {"fail": True}
    import pyagent.projects as PJ

    real_build = PJ.build_agent

    def flaky(ctx_, **kw):
        if state["fail"]:
            state["fail"] = False
            raise ProjectDirError(kw.get("project_root", "?"), "权限不足（模拟）")
        return real_build(ctx_, **kw)

    monkeypatch.setattr(PJ, "build_agent", flaky)

    r1 = client.post("/api/prompt", json={"text": "hi", "project": "p1", "agent": "A"})
    assert r1.status_code == 409
    assert "权限不足" in r1.json().get("error", "")

    # 失败不缓存：第二次请求会重试并成功
    r2 = client.post("/api/prompt", json={"text": "hi", "project": "p1", "agent": "A"})
    assert r2.status_code == 202
