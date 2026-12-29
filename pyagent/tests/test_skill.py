"""M10 技能（skill）模块测试。

对应 specs/12-skill.md §14 的验收标准。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from pyagent.kernel import Context
from pyagent.llm import TextBlock, UserMessage
from pyagent.skill import (
    FilesystemSkillProvider,
    FrontmatterError,
    SkillCandidate,
    SkillDefinition,
    SkillInvocation,
    SkillsService,
    SkillSummary,
    create_skill_tool,
    find_project_root,
    is_skill_name,
    parse_skill_markdown,
    render_catalog_message,
    render_skill_content,
    skill_tool,
    split_frontmatter,
)
from pyagent.skill.plugin import SkillPlugin, _catalog_text_of
from pyagent.tools import ToolsService


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

def _write_skill(root: Path, name: str, *, description: str = "测试技能",
                 body: str = "按这个步骤做。\n", when_to_use: str | None = None,
                 extra: str = "", form: str = "dir") -> Path:
    """在 root/.dsh/skills 写一个 skill（dir 形态 <name>/SKILL.md 或 file 形态 <name>.md）。"""
    base = root / ".dsh" / "skills"
    fm = ["---", f"name: {name}", f"description: {description}"]
    if when_to_use:
        fm.append(f"when-to-use: {when_to_use}")
    if extra:
        fm.append(extra)
    fm.append("---")
    text = "\n".join(fm) + "\n" + body
    if form == "dir":
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        p = d / "SKILL.md"
    else:
        base.mkdir(parents=True, exist_ok=True)
        p = base / f"{name}.md"
    p.write_text(text, encoding="utf-8")
    return p


def _project(tmp_path: Path) -> Path:
    """建一个带 .git 的项目根。"""
    (tmp_path / ".git").mkdir(exist_ok=True)
    return tmp_path


def _skills_service(ctx: Context) -> SkillsService:
    svc = SkillsService(ctx)
    ctx.provide("skills", svc)
    svc.register_provider("filesystem", FilesystemSkillProvider())
    return svc


def _ctx_with_skill(root: Path) -> tuple[Context, SkillsService]:
    ctx = Context.root()
    svc = _skills_service(ctx)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    tools.register(skill_tool)
    tools.register(create_skill_tool)
    return ctx, svc


def _plugin_ctx() -> Context:
    """用 SkillPlugin 完整注册（skills + 2 工具 + pre-step 注入）。"""
    ctx = Context.root()
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    SkillPlugin().apply(ctx, {})
    return ctx


# ---------------------------------------------------------------------------
# 1. frontmatter
# ---------------------------------------------------------------------------

def test_parse_frontmatter_basic():
    p = parse_skill_markdown(
        "---\nname: code-review\ndescription: 审查代码\nwhen-to-use: 要评审时\n---\n正文\n",
        fallback_name="fallback")
    assert p.name == "code-review"
    assert p.description == "审查代码"
    assert p.when_to_use == "要评审时"
    assert p.content == "正文\n"
    assert p.model_invocable is True


def test_parse_frontmatter_missing_name_uses_fallback():
    p = parse_skill_markdown("---\ndescription: d\n---\nbody\n", fallback_name="my-skill")
    assert p.name == "my-skill"
    assert p.description == "d"


def test_parse_frontmatter_missing_description_raises():
    with pytest.raises(FrontmatterError):
        parse_skill_markdown("---\nname: x\n---\nbody\n", fallback_name="x")


def test_parse_frontmatter_no_frontmatter_keeps_whole_body():
    meta, body = split_frontmatter("just markdown\n")
    assert meta == {}
    assert body == "just markdown\n"
    with pytest.raises(FrontmatterError):
        parse_skill_markdown("just markdown\n", fallback_name="x")   # 没 description


def test_parse_frontmatter_invalid_yaml_raises():
    with pytest.raises(FrontmatterError):
        parse_skill_markdown("---\nname: [unclosed\n---\nbody\n", fallback_name="x")


def test_parse_frontmatter_invocation_flags():
    p = parse_skill_markdown(
        "---\nname: x\ndescription: d\ndisable-model-invocation: true\nuser-invocable: false\n---\nb\n",
        fallback_name="x")
    assert p.model_invocable is False
    assert p.user_invocable is False


def test_skill_name_rules():
    assert is_skill_name("code-review")
    assert is_skill_name("a1")
    assert not is_skill_name("CodeReview")
    assert not is_skill_name("../evil")
    assert not is_skill_name("a/b")
    assert not is_skill_name("")


# ---------------------------------------------------------------------------
# 2. 发现：两种形态
# ---------------------------------------------------------------------------

async def test_discover_dir_form(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "code-review", description="审查代码")
    svc = _skills_service(Context.root())
    skills = await svc.list(cwd=str(proj))
    assert [s.name for s in skills] == ["code-review"]
    assert skills[0].description == "审查代码"
    assert skills[0].source == "project-dsh"
    assert skills[0].directory is not None


async def test_discover_single_file_form(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "quick-note", form="file")
    svc = _skills_service(Context.root())
    skills = await svc.list(cwd=str(proj))
    assert [s.name for s in skills] == ["quick-note"]


async def test_discover_skips_invalid_names_and_missing_desc(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "ok-one")
    bad_dir = proj / ".dsh" / "skills" / "Bad_Name"
    bad_dir.mkdir(parents=True)
    (bad_dir / "SKILL.md").write_text("---\ndescription: d\n---\n", encoding="utf-8")
    nodesc = proj / ".dsh" / "skills" / "no-desc"
    nodesc.mkdir(parents=True)
    (nodesc / "SKILL.md").write_text("---\nname: no-desc\n---\nbody\n", encoding="utf-8")
    svc = _skills_service(Context.root())
    skills = await svc.list(cwd=str(proj))
    assert [s.name for s in skills] == ["ok-one"]


async def test_discover_sorted_by_name(tmp_path):
    proj = _project(tmp_path)
    for n in ("zeta", "alpha", "mid"):
        _write_skill(proj, n)
    svc = _skills_service(Context.root())
    skills = await svc.list(cwd=str(proj))
    assert [s.name for s in skills] == ["alpha", "mid", "zeta"]


def test_find_project_root_walks_up():
    import tempfile
    base = os.path.realpath(tempfile.mkdtemp(prefix="projroot-"))
    plain_root = os.path.realpath(tempfile.mkdtemp(prefix="projroot-nogit-"))
    try:
        os.makedirs(os.path.join(base, ".git"), exist_ok=True)
        sub = os.path.join(base, "a", "b", "c")
        os.makedirs(sub)
        assert find_project_root(sub) == base
        # 没有 .git（且祖先也没有）→ 用 cwd 自身
        plain = os.path.join(plain_root, "no-git")
        os.makedirs(plain)
        assert find_project_root(plain) == plain
    finally:
        import shutil
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(plain_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3. 列表：rank / 去重 / 作用域 / 运行时注册
# ---------------------------------------------------------------------------

def _fixed_provider(name: str, skills: list[SkillSummary]):
    from pyagent.skill import SkillLookupOptions

    class P:
        async def list(self, options: SkillLookupOptions):
            return [SkillCandidate(summary=s) for s in skills]

        async def get(self, candidate, options):
            return SkillDefinition(**{**candidate.summary.__dict__, "content": f"body:{candidate.summary.name}"})

    return name, P()


async def test_rank_lower_wins():
    ctx = Context.root()
    svc = SkillsService(ctx)
    s_low = SkillSummary(name="x", description="low", rank=10, provider="p1")
    s_high = SkillSummary(name="x", description="high", rank=200, provider="p2")
    svc._providers.append(_fixed_provider("p1", [s_low]))
    svc._providers.append(_fixed_provider("p2", [s_high]))
    skills = await svc.list()
    assert len(skills) == 1 and skills[0].description == "low"


async def test_runtime_register_and_dispose():
    ctx = Context.root()
    svc = SkillsService(ctx)
    d = svc.register(SkillDefinition(name="r1", description="运行时", content="body"))
    skills = await svc.list()
    assert [s.name for s in skills] == ["r1"]
    d()
    assert await svc.list() == []


async def test_scoped_register_shadows_global():
    ctx = Context.root()
    svc = SkillsService(ctx)
    svc.register(SkillDefinition(name="shared", description="global", content="g"))
    key = object()
    svc.register(SkillDefinition(name="shared", description="scoped", content="s"), scope=key)
    global_list = await svc.list()
    scoped_list = await svc.list(scope=key)
    assert global_list[0].description == "global"
    assert scoped_list[0].description == "scoped"


async def test_provider_error_marks_snapshot_incomplete():
    ctx = Context.root()
    svc = SkillsService(ctx)

    class Bad:
        async def list(self, options):
            raise RuntimeError("boom")

        async def get(self, candidate, options):
            return None

    svc._providers.append(("bad", Bad()))
    snap = await svc.snapshot()
    assert snap.complete is False
    assert snap.skills == []


# ---------------------------------------------------------------------------
# 4. get：每次重新读（正文改后即生效）
# ---------------------------------------------------------------------------

async def test_get_rereads_file(tmp_path):
    proj = _project(tmp_path)
    p = _write_skill(proj, "changing", body="第一版\n")
    svc = _skills_service(Context.root())
    d1 = await svc.get("changing", cwd=str(proj))
    assert "第一版" in d1.content
    p.write_text(p.read_text(encoding="utf-8").replace("第一版", "第二版"), encoding="utf-8")
    d2 = await svc.get("changing", cwd=str(proj))
    assert "第二版" in d2.content


# ---------------------------------------------------------------------------
# 5. 渲染
# ---------------------------------------------------------------------------

def test_render_skill_content_shape():
    d = SkillDefinition(name="code-review", description="d", content="步骤一\n步骤二",
                        directory="/x/.dsh/skills/code-review")
    out = render_skill_content(d)
    assert out.startswith('<skill_content name="code-review">')
    assert "<skill_resources>" in out
    assert "Base directory for this skill: /x/.dsh/skills/code-review" in out
    assert "<skill_instructions>" in out
    assert "步骤一" in out
    assert out.rstrip().endswith("</skill_content>")


def test_render_skill_content_scripts_dir():
    d = SkillDefinition(name="s", description="d", content="x",
                        directory="/d", scripts_dir="/d/scripts")
    out = render_skill_content(d)
    assert "Scripts directory: /d/scripts" in out


def test_render_catalog_message():
    s = SkillSummary(name="a", description="<desc> & more")
    out = render_catalog_message([s])
    assert "<available_skills>" in out
    assert "- name: a" in out
    assert "<desc>" not in out          # 转义
    assert "&lt;desc&gt;" in out


# ---------------------------------------------------------------------------
# 6. skill 工具
# ---------------------------------------------------------------------------

async def test_skill_tool_loads(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "code-review", description="审查代码", body="第一步：读代码。\n")
    ctx, svc = _ctx_with_skill(proj)
    tools = ctx.tools

    class _R:
        pass
    from pyagent.tools.types import ToolRunContext

    rc = ToolRunContext(call_id="c1", token="t", ctx=ctx, session=None)
    # 用 fake session 提供 cwd 容易；这里直接 chdir 到项目根
    old = os.getcwd()
    os.chdir(proj)
    try:
        out = await tools.execute("skill", {"name": "code-review"})
    finally:
        os.chdir(old)
    assert out.is_error is False
    text = out.content[0]["text"]
    assert '<skill_content name="code-review">' in text
    assert "第一步：读代码。" in text


async def test_skill_tool_rejects_unknown_and_disabled(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "hidden", extra="disable-model-invocation: true")
    ctx, svc = _ctx_with_skill(proj)
    tools = ctx.tools
    old = os.getcwd(); os.chdir(proj)
    try:
        out1 = await tools.execute("skill", {"name": "nope"})
        out2 = await tools.execute("skill", {"name": "hidden"})
    finally:
        os.chdir(old)
    assert out1.is_error is True
    assert out2.is_error is True
    assert "not available" in out2.content[0]["text"]


# ---------------------------------------------------------------------------
# 7. create_skill 工具（B）
# ---------------------------------------------------------------------------

async def test_create_skill_writes_file_and_is_loaded(tmp_path):
    proj = _project(tmp_path)
    ctx, svc = _ctx_with_skill(proj)
    tools = ctx.tools
    old = os.getcwd(); os.chdir(proj)
    try:
        out = await tools.execute("create_skill", {
            "name": "my-flow",
            "description": "我的流程",
            "when_to_use": "当需要时",
            "content": "步骤一\n步骤二",
        })
        assert out.is_error is False, out.content
        target = proj / ".dsh" / "skills" / "my-flow" / "SKILL.md"
        assert target.exists()
        text = target.read_text(encoding="utf-8")
        assert "name: my-flow" in text and "description: 我的流程" in text
        assert "when-to-use: 当需要时" in text
        assert "步骤一" in text
        # 下一次 list 能看到
        skills = await svc.list(cwd=str(proj))
        assert "my-flow" in [s.name for s in skills]
        # skill 工具能加载
        out2 = await tools.execute("skill", {"name": "my-flow"})
        assert out2.is_error is False
        assert "步骤一" in out2.content[0]["text"]
    finally:
        os.chdir(old)


async def test_create_skill_rejects_duplicate_and_bad_names(tmp_path):
    proj = _project(tmp_path)
    ctx, svc = _ctx_with_skill(proj)
    tools = ctx.tools
    old = os.getcwd(); os.chdir(proj)
    try:
        await tools.execute("create_skill", {
            "name": "dup", "description": "d", "content": "c"})
        out = await tools.execute("create_skill", {
            "name": "dup", "description": "d", "content": "c"})
        assert out.is_error is True
        assert "already exists" in out.content[0]["text"]

        out_bad = await tools.execute("create_skill", {
            "name": "Bad_Name", "description": "d", "content": "c"})
        assert out_bad.is_error is True
        out_trav = await tools.execute("create_skill", {
            "name": "../evil", "description": "d", "content": "c"})
        assert out_trav.is_error is True
    finally:
        os.chdir(old)


async def test_create_skill_denied_under_read_only_sandbox(tmp_path):
    proj = _project(tmp_path)
    ctx = Context.root()
    svc = _skills_service(ctx)
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    tools.register(create_skill_tool)

    from pyagent.fs import SandboxFsService
    fs = SandboxFsService(ctx)
    ctx.provide("fs", fs)

    class FakePolicySvc:
        def resolve(self, agent=None, **kw):
            from pyagent.sandbox import SandboxPolicy
            return SandboxPolicy(mode="read-only")
    ctx.provide("sandbox_policy", FakePolicySvc())

    old = os.getcwd(); os.chdir(proj)
    try:
        out = await tools.execute("create_skill", {
            "name": "ro-skill", "description": "d", "content": "c"})
    finally:
        os.chdir(old)
    assert out.is_error is True
    assert not (proj / ".dsh" / "skills" / "ro-skill" / "SKILL.md").exists()


# ---------------------------------------------------------------------------
# 8. 目录注入（agent/pre-step）
# ---------------------------------------------------------------------------

class _FakeSession:
    def __init__(self, cwd: str):
        self.cwd = cwd
        self.log: list[Any] = []
        self._append: list[Any] = []


class _FakeAgent:
    def __init__(self, session):
        self.session = session
        self.id = "agent-1"


async def test_pre_step_injects_catalog_and_replaces_on_change(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "alpha", description="第一个")
    ctx = _plugin_ctx()

    from pyagent.agent.types import EnterDecision
    session = _FakeSession(str(proj))
    agent = _FakeAgent(session)

    # 先放一条 user 消息进 decision
    user_msg = UserMessage(content=(TextBlock(text="hi"),))
    decision = EnterDecision(messages=(user_msg,))

    async def nxt():
        return decision

    # 第一次：注入目录
    out = await _pre_step(ctx, {"agent": agent, "messages": [user_msg]}, nxt)
    assert out.kind == "enter"
    catalog = [m for m in out.messages if _catalog_text_of(m) is not None]
    assert len(catalog) == 1
    assert "<available_skills>" in catalog[0].content[0].text
    assert "alpha" in catalog[0].content[0].text
    # 会话里记下来（模拟 session 追加）
    session.log.append(_ev(catalog[0]))

    # 第二次：skill 不变 → 不注入（返回原 decision）
    out2 = await _pre_step(ctx, {"agent": agent, "messages": [user_msg]}, nxt)
    assert out2 is decision

    # 第三次：新增 skill → 替换旧目录消息
    _write_skill(proj, "beta", description="第二个")
    out3 = await _pre_step(ctx, {"agent": agent, "messages": [user_msg]}, nxt)
    catalogs = [m for m in out3.messages if _catalog_text_of(m) is not None]
    assert len(catalogs) == 1
    assert "beta" in catalogs[0].content[0].text and "alpha" in catalogs[0].content[0].text


def _ev(msg):
    from types import SimpleNamespace
    return SimpleNamespace(type="user/message", data=SimpleNamespace(message=msg))


async def _pre_step(ctx, payload, nxt):
    """直接调用 ctx 上注册的 agent/pre-step 监听者（模拟 TurnLoop 的 waterfall）。"""
    from pyagent.kernel.events import EventsService
    events = ctx.events
    listeners = events.listeners_of("agent/pre-step")
    # 最后一个监听者（最新注册）是 skill 的
    for cb in reversed(listeners):
        res = cb(payload, nxt)
        if hasattr(res, "__await__"):
            res = await res
        return res
    raise AssertionError("no pre-step listener registered")


async def test_pre_step_no_inject_when_no_skills(tmp_path):
    proj = _project(tmp_path)
    ctx = _plugin_ctx()
    from pyagent.agent.types import EnterDecision
    session = _FakeSession(str(proj))
    agent = _FakeAgent(session)
    user_msg = UserMessage(content=(TextBlock(text="hi"),))
    decision = EnterDecision(messages=(user_msg,))

    async def nxt():
        return decision

    out = await _pre_step(ctx, {"agent": agent, "messages": [user_msg]}, nxt)
    assert out is decision
    assert [m for m in out.messages if _catalog_text_of(m) is not None] == []


async def test_pre_step_disabled_skill_not_in_catalog(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "shown", description="可见")
    _write_skill(proj, "hidden", description="隐藏", extra="disable-model-invocation: true")
    ctx = _plugin_ctx()
    from pyagent.agent.types import EnterDecision
    session = _FakeSession(str(proj))
    agent = _FakeAgent(session)
    user_msg = UserMessage(content=(TextBlock(text="hi"),))
    decision = EnterDecision(messages=(user_msg,))

    async def nxt():
        return decision

    out = await _pre_step(ctx, {"agent": agent, "messages": [user_msg]}, nxt)
    catalog = [m for m in out.messages if _catalog_text_of(m) is not None][0]
    text = catalog.content[0].text
    assert "shown" in text
    assert "hidden" not in text


# ---------------------------------------------------------------------------
# 9. 脚本目录（资源）
# ---------------------------------------------------------------------------

async def test_scripts_dir_exposed(tmp_path):
    proj = _project(tmp_path)
    _write_skill(proj, "with-scripts", body="用 scripts/run.py\n")
    scripts = proj / ".dsh" / "skills" / "with-scripts" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "run.py").write_text("print(1)\n", encoding="utf-8")
    svc = _skills_service(Context.root())
    skills = await svc.list(cwd=str(proj))
    s = [x for x in skills if x.name == "with-scripts"][0]
    assert s.scripts_dir is not None and s.scripts_dir.endswith("scripts")
    d = await svc.get("with-scripts", cwd=str(proj))
    out = render_skill_content(d)
    assert "Scripts directory:" in out
