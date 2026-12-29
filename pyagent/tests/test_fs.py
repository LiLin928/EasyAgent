"""M7 文件系统（fs）验收测试。

对应 specs/10-fs.md §11 的 8 条验收标准 + 边界情形。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from pyagent.fs import (
    Absent,
    CreateIfAbsent,
    FsEditIntent,
    FsError,
    FsTarget,
    LocalFsService,
    Present,
    ReadOptions,
    ReplaceIfVersion,
    SandboxFsService,
    version_of,
)
from pyagent.kernel import Context


def _svc(tmp_path: Path) -> tuple[Context, LocalFsService]:
    ctx = Context.root()
    svc = LocalFsService(ctx)
    ctx.provide("fs", svc)
    return ctx, svc


def _target(tmp_path: Path, name: str = "f.txt") -> FsTarget:
    p = tmp_path / name
    return FsTarget(absolute_path=str(p), display_path=str(p))


# ---------------------------------------------------------------------------
# 1. 未读编辑被拒：直接 edit 未读过的文件 → FS_NOT_OBSERVED
# ---------------------------------------------------------------------------

async def test_edit_without_reading_is_rejected(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "a.txt")
    Path(t.absolute_path).write_text("hello", encoding="utf-8")

    class Owner:
        pass

    with pytest.raises(FsError) as exc:
        svc.policy.edit_intent(t, actor=Owner())
    assert exc.value.code == "FS_NOT_OBSERVED"


# ---------------------------------------------------------------------------
# 2. 读后可编辑：读 → 改，成功
# ---------------------------------------------------------------------------

async def test_read_then_edit_succeeds(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "b.txt")
    Path(t.absolute_path).write_text("hello", encoding="utf-8")

    class Owner:
        pass

    owner = Owner()
    svc._actor = owner                       # read 记录的观测 owner
    await svc.read(t)
    intent = svc.policy.edit_intent(t, actor=owner)
    res = await svc.edit(t, intent, lambda old: old + " world")
    assert res.written == len("hello world")
    assert Path(t.absolute_path).read_text(encoding="utf-8") == "hello world"


# ---------------------------------------------------------------------------
# 3. 写入不覆盖：write 到已存在但未读的文件 → EEXIST，内容不变
# ---------------------------------------------------------------------------

async def test_write_create_does_not_overwrite_existing(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "c.txt")
    Path(t.absolute_path).write_text("original", encoding="utf-8")

    intent = svc.policy.write_intent(t, actor=ctx)   # 没读过 → createIfAbsent
    assert isinstance(intent, CreateIfAbsent)
    with pytest.raises(FsError) as exc:
        await svc.write(t, b"new content", intent)
    assert exc.value.code == "FS_ALREADY_EXISTS"
    assert Path(t.absolute_path).read_text(encoding="utf-8") == "original"


# ---------------------------------------------------------------------------
# 4. CAS 冲突：读文件 → 外部改文件 → 再 edit → FS_VERSION_CONFLICT
# ---------------------------------------------------------------------------

async def test_cas_version_conflict(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "d.txt")
    Path(t.absolute_path).write_text("v1", encoding="utf-8")

    class Owner:
        pass

    owner = Owner()
    svc._actor = owner
    await svc.read(t)
    intent = svc.policy.edit_intent(t, actor=owner)

    # 外部改文件
    Path(t.absolute_path).write_text("v2-changed", encoding="utf-8")

    with pytest.raises(FsError) as exc:
        await svc.edit(t, intent, lambda old: "overwrite")
    assert exc.value.code == "FS_VERSION_CONFLICT"


# ---------------------------------------------------------------------------
# 5. 只读沙箱：sandbox.mode='read-only' 时 write 被拒，错误含沙箱标记
# ---------------------------------------------------------------------------

async def test_sandbox_read_only_rejects_write(tmp_path: Path):
    ctx = Context.root()
    # 假 sandbox_policy：read-only
    from pyagent.sandbox import SandboxPolicy

    class FakePolicySvc:
        def resolve(self, agent=None, **kw):
            return SandboxPolicy(mode="read-only")

    ctx.provide("sandbox_policy", FakePolicySvc())
    svc = SandboxFsService(ctx)
    ctx.provide("fs", svc)
    t = _target(tmp_path, "e.txt")

    with pytest.raises(FsError) as exc:
        await svc.write(t, b"x", CreateIfAbsent())
    assert "sandbox:" in str(exc.value).lower()
    assert "read-only" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# 6. 越界拒绝：写入 writable_roots 之外 → 拒绝
# ---------------------------------------------------------------------------

async def test_sandbox_write_outside_workspace_rejected(tmp_path: Path):
    ctx = Context.root()
    ws = tmp_path / "ws"
    ws.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    from pyagent.sandbox import SandboxPolicy

    class FakePolicySvc:
        def resolve(self, agent=None, **kw):
            return SandboxPolicy(mode="workspace-write",
                                 writable_roots=(os.path.realpath(str(ws)),))

    ctx.provide("sandbox_policy", FakePolicySvc())
    svc = SandboxFsService(ctx)
    ctx.provide("fs", svc)

    inside = FsTarget(absolute_path=str(ws / "ok.txt"), display_path="ok.txt")
    outside = FsTarget(absolute_path=str(other / "bad.txt"), display_path="bad.txt")

    await svc.write(inside, b"ok", CreateIfAbsent())          # 工作区之内 → 允许
    with pytest.raises(FsError) as exc:
        await svc.write(outside, b"bad", CreateIfAbsent())
    assert "workspace-write" in str(exc.value) or "sandbox" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# 7. 观测状态隔离：session A 读过的文件，session B edit 仍报 FS_NOT_OBSERVED
# ---------------------------------------------------------------------------

async def test_observation_state_isolated_by_owner(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "g.txt")
    Path(t.absolute_path).write_text("hello", encoding="utf-8")

    class Session:
        pass

    session_a = Session()
    session_b = Session()
    # 用显式 actor 记录 A 的观测
    svc.policy.observe(t, Present(version=version_of(t.absolute_path)), session_a)

    # A 能编辑
    intent_a = svc.policy.edit_intent(t, actor=session_a)
    assert intent_a.version == version_of(t.absolute_path)

    # B 没读过 → FS_NOT_OBSERVED
    with pytest.raises(FsError) as exc:
        svc.policy.edit_intent(t, actor=session_b)
    assert exc.value.code == "FS_NOT_OBSERVED"


# ---------------------------------------------------------------------------
# 8. O_EXCL 原子性：并发两个 createIfAbsent → 只有一个成功
# ---------------------------------------------------------------------------

async def test_o_excl_atomicity(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "h.txt")

    results = await asyncio.gather(
        svc.write(t, b"one", CreateIfAbsent()),
        svc.write(t, b"two", CreateIfAbsent()),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    errs = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1
    assert len(errs) == 1
    assert isinstance(errs[0], FsError) and errs[0].code == "FS_ALREADY_EXISTS"


# ---------------------------------------------------------------------------
# 附加：ReadOptions / FS_TOO_LARGE / FS_IS_DIRECTORY
# ---------------------------------------------------------------------------

async def test_read_too_large(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "big.txt")
    Path(t.absolute_path).write_text("x" * 100)
    with pytest.raises(FsError) as exc:
        await svc.read(t, ReadOptions(max_bytes=10))
    assert exc.value.code == "FS_TOO_LARGE"


async def test_read_directory(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    d = FsTarget(absolute_path=str(tmp_path), display_path=str(tmp_path))
    with pytest.raises(FsError) as exc:
        await svc.read(d)
    assert exc.value.code == "FS_IS_DIRECTORY"


async def test_read_missing_file_records_absent(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    seen = []
    ctx.on("fs/observed", lambda target, obs, actor: seen.append(obs))
    t = _target(tmp_path, "missing.txt")
    with pytest.raises(FsError) as exc:
        await svc.read(t)
    assert exc.value.code == "FS_NOT_FOUND"
    assert seen and isinstance(seen[-1], Absent)


async def test_replace_after_read_uses_cas(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    t = _target(tmp_path, "cas.txt")
    Path(t.absolute_path).write_text("v1", encoding="utf-8")

    class Owner:
        pass

    owner = Owner()
    svc._actor = owner
    await svc.read(t)
    intent = svc.policy.write_intent(t, actor=owner)
    assert isinstance(intent, ReplaceIfVersion)
    await svc.write(t, b"v2", intent)
    assert Path(t.absolute_path).read_text(encoding="utf-8") == "v2"


# ---------------------------------------------------------------------------
# 附加：list / stat
# ---------------------------------------------------------------------------

async def test_list_and_stat(tmp_path: Path):
    ctx, svc = _svc(tmp_path)
    (tmp_path / "one.txt").write_text("1")
    (tmp_path / "sub").mkdir()
    t = FsTarget(absolute_path=str(tmp_path), display_path=str(tmp_path))
    entries = await svc.list(t)
    names = {e.name for e in entries}
    assert {"one.txt", "sub"} <= names
    st = await svc.stat(_target(tmp_path, "one.txt"))
    assert st.size == 1 and not st.is_dir


# ---------------------------------------------------------------------------
# 附加（改造 2）：SandboxFsService 按 agent 校验（workspace-write 路径检查）
# ---------------------------------------------------------------------------

async def test_sandbox_fs_checks_agent_cwd(tmp_path: Path):
    """传入 agent 时：workspace-write 只允许写 agent.meta["cwd"] 内。"""
    from pyagent.fs import FsError
    from pyagent.sandbox import SandboxPolicyService

    ctx = Context.root()
    ctx.provide("sandbox_policy", SandboxPolicyService(ctx, default_mode="workspace-write"))
    svc = SandboxFsService(ctx)

    ws_a = tmp_path / "A"
    ws_b = tmp_path / "B"
    ws_a.mkdir(); ws_b.mkdir()

    class _Agent:
        meta = {"cwd": str(ws_a)}

    a = _Agent()
    inside = FsTarget(absolute_path=str(ws_a / "ok.txt"), display_path="ok.txt")
    outside = FsTarget(absolute_path=str(ws_b / "bad.txt"), display_path="bad.txt")

    await svc.write(inside, b"ok", CreateIfAbsent(), agent=a)   # A 目录内 → 允许
    with pytest.raises(FsError) as exc:
        await svc.write(outside, b"bad", CreateIfAbsent(), agent=a)
    assert exc.value.code == "FS_SANDBOX_DENIED"


async def test_sandbox_fs_without_agent_keeps_old_behavior(tmp_path: Path):
    """不传 agent 时保持旧行为：writable_roots 为空 → 不检查（向后兼容）。"""
    from pyagent.sandbox import SandboxPolicyService

    ctx = Context.root()
    ctx.provide("sandbox_policy", SandboxPolicyService(ctx, default_mode="workspace-write"))
    svc = SandboxFsService(ctx)
    t = FsTarget(absolute_path=str(tmp_path / "x.txt"), display_path="x.txt")
    # agent=None → sp.resolve(None) → writable_roots=() → 旧行为不拦截
    await svc.write(t, b"x", CreateIfAbsent())
    assert Path(t.absolute_path).exists()


# ---------------------------------------------------------------------------
# 回归：write_file 覆盖已存在文件（观测 owner 必须与 write_intent 的 actor 一致）
# ---------------------------------------------------------------------------

async def test_write_file_overwrites_existing_with_same_owner(tmp_path: Path):
    """read(actor=session) 记录观测后，write_intent(session) 应返回 replaceIfVersion。"""
    from pyagent.fs import FsTarget, ReplaceIfVersion
    from pyagent.fs.observation import ObservationPolicy
    from pyagent.fs.types import version_of

    ctx = Context.root()
    svc = LocalFsService(ctx)
    ctx.provide("fs", svc)

    class _Sess:
        pass

    sess = _Sess()
    t = FsTarget(absolute_path=str(tmp_path / "x.txt"),
                 display_path=str(tmp_path / "x.txt"))
    Path(t.absolute_path).write_text("old", encoding="utf-8")

    await svc.read(t, actor=sess)          # 读并记录观测（owner=sess）
    intent = svc.policy.write_intent(t, sess)
    assert isinstance(intent, ReplaceIfVersion)
    await svc.write(t, b"new", intent)
    assert Path(t.absolute_path).read_text(encoding="utf-8") == "new"


async def test_write_file_tool_overwrites_existing(tmp_path: Path):
    """write_file 工具第二次写同一路径：第一次 createIfAbsent，第二次用 CAS 覆盖。"""
    from pyagent.fs import FsTarget  # noqa: F401
    from pyagent.tools.builtin import _write_file_exec
    from pyagent.tools.types import ToolRunContext

    ctx = Context.root()
    svc = LocalFsService(ctx)
    ctx.provide("fs", svc)

    class _Sess:
        pass

    rc = ToolRunContext(call_id="c1", token="t", ctx=ctx, session=_Sess(), agent=None)
    f = tmp_path / "y.txt"
    await _write_file_exec({"path": str(f), "content": "one"}, rc)
    assert f.read_text(encoding="utf-8") == "one"
    out = await _write_file_exec({"path": str(f), "content": "two"}, rc)
    assert out["written"] == 3
    assert f.read_text(encoding="utf-8") == "two"
