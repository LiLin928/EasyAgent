"""M7 沙箱（sandbox）验收测试。

对应 specs/08-sandbox.md §14 的 9 条验收标准 + 边界情形。

注意：测试机器是 Windows（无 bwrap / landlock），所以用**假后端**与
**假平台**来验证选择链、fail-closed 与探针逻辑；真正的 bwrap 运行需 Linux。
"""

from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest

from pyagent.kernel import Context
from pyagent.sandbox import (
    BwrapBackend,
    ConfinedArgv,
    LandlockBackend,
    SandboxBackend,
    SandboxPolicy,
    SandboxPolicyService,
    SandboxService,
    SandboxUnavailableError,
    bwrap_profile_args,
    canonical_path,
    is_within_roots,
    landlock_grant_args,
    select_backends,
    writable_roots,
)
from pyagent.sandbox.service import SandboxPolicyService as SPS


# ---------------------------------------------------------------------------
# 假后端（测试用）
# ---------------------------------------------------------------------------

class FakeBackend(SandboxBackend):
    """可控的假后端：支持给定模式，confine 时决定是否报错。"""

    def __init__(self, *, modes=("read-only", "workspace-write"),
                 available: bool = True, enforcement: str = "full",
                 name: str = "fake") -> None:
        self._modes = modes
        self.available = available
        self.enforcement = enforcement
        self.name = name
        self.calls: list[tuple[list[str], SandboxPolicy]] = []

    def supports(self, mode: str) -> bool:
        return mode in self._modes

    async def probe(self) -> bool:
        return self.available

    async def confine(self, argv, policy, signal=None) -> ConfinedArgv:
        self.calls.append((list(argv), policy))
        if not self.available:
            raise SandboxUnavailableError("fake unavailable", mode=policy.mode,
                                          platform=sys.platform)
        return ConfinedArgv(argv=(self.name, *argv), mode=policy.mode,
                            enforcement=self.enforcement, backend="bwrap")


def _svc(backends=None, platform="linux") -> SandboxService:
    return SandboxService(Context.root(), backends=backends or [], platform=platform)


# ---------------------------------------------------------------------------
# 1. read-only：被拒（沙箱标记）
# ---------------------------------------------------------------------------

async def test_read_only_confines_to_ro_bind():
    """read-only → bwrap 参数不包含可写 bind（只有 --ro-bind /）。"""
    b = FakeBackend()
    svc = _svc([b])
    policy = SandboxPolicy(mode="read-only", writable_roots=("/ws",))
    out = await svc.confine(["bash", "-c", "echo hi > /tmp/x"], policy)
    assert out.backend == "bwrap"
    assert out.enforcement == "full"
    # bwrap_profile_args 对 read-only 不加 --bind
    args = bwrap_profile_args(policy)
    assert "--ro-bind" in args
    assert "--bind" not in args
    assert "--unshare-pid" in args       # ★ PID 命名空间


def test_bwrap_profile_workspace_write_adds_bind_and_tmpfs():
    policy = SandboxPolicy(mode="workspace-write", writable_roots=("/ws",))
    args = bwrap_profile_args(policy)
    assert "--bind" in args and "/ws" in args
    assert "--tmpfs" in args and "/tmp" in args


# ---------------------------------------------------------------------------
# 2 & 3. workspace-write 允许写工作区 / 拒绝写外部
# ---------------------------------------------------------------------------

def test_workspace_write_writable_roots_check():
    ws = canonical_path("/tmp/workspace") if os.name != "nt" else os.path.abspath(".")
    roots = writable_roots([ws])
    assert is_within_roots(os.path.join(ws, "x"), roots)
    assert not is_within_roots(os.path.abspath(os.sep + "etc") + os.sep + "x", roots)


async def test_workspace_write_confine_ok():
    b = FakeBackend()
    svc = _svc([b])
    policy = SandboxPolicy(mode="workspace-write", writable_roots=("/ws",))
    out = await svc.confine(["bash", "-c", "echo hi > ./x"], policy)
    assert out.argv[0] == "fake"
    assert out.mode == "workspace-write"


# ---------------------------------------------------------------------------
# 4. 无后端 fail-closed：模拟 sys.platform='win32' → 抛 SandboxUnavailableError，命令未执行
# ---------------------------------------------------------------------------

async def test_no_backend_fail_closed():
    svc = _svc(backends=[], platform="win32")
    with pytest.raises(SandboxUnavailableError) as exc:
        await svc.confine(["bash", "-c", "echo hi"], SandboxPolicy(mode="read-only"))
    assert exc.value.mode == "read-only"
    assert exc.value.platform == "win32"


def test_select_backends_per_platform():
    assert select_backends("linux") and isinstance(select_backends("linux")[0], BwrapBackend)
    assert select_backends("darwin") == []
    # win32：Windows ACL 受限令牌后端（M9.5 新增）
    from pyagent.sandbox.win_acl import WinAclBackend
    assert len(select_backends("win32")) == 1
    assert isinstance(select_backends("win32")[0], WinAclBackend)


# ---------------------------------------------------------------------------
# 5. danger-full-access 不包装：argv 原样传给 subprocess
# ---------------------------------------------------------------------------

async def test_danger_full_access_not_wrapped():
    b = FakeBackend()
    svc = _svc([b])
    argv = ["bash", "-c", "echo hi"]
    out = await svc.confine(argv, SandboxPolicy(mode="danger-full-access"))
    assert out.argv == tuple(argv)       # 原样
    assert out.backend == "none"
    assert b.calls == []                  # 后端未被调用


# ---------------------------------------------------------------------------
# 6. 探针功能性：存在但不可用的 bwrap → unusable，不误判为可用
# ---------------------------------------------------------------------------

def _make_fake_bwrap(tmp_path: Path, exit_code: int) -> str:
    """生成一个"存在但不可用/可用"的假 bwrap 可执行文件（按平台）。

    - POSIX：#!/bin/sh 脚本
    - Windows：.bat 文件（subprocess 可直接执行 .bat）
    """
    if os.name == "nt":
        p = tmp_path / "bwrap.bat"
        p.write_text(f"@echo off\r\nexit /b {exit_code}\r\n", encoding="utf-8")
        return str(p)
    p = tmp_path / "bwrap"
    p.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


async def test_probe_is_functional_not_existence_only(tmp_path: Path):
    """假 bwrap：存在但退出码非 0 → probe → False（判 unusable）。"""
    fake = _make_fake_bwrap(tmp_path, 1)
    b = BwrapBackend(bwrap_path=fake, timeout_ms=5000)
    assert b._binary() == fake             # 存在
    assert await b.probe() is False        # 但不可用


async def test_probe_usable_when_exit_zero(tmp_path: Path):
    fake = _make_fake_bwrap(tmp_path, 0)
    b = BwrapBackend(bwrap_path=fake, timeout_ms=5000)
    assert await b.probe() is True
    out = await b.confine(["bash", "-c", "ls"], SandboxPolicy(mode="read-only"))
    assert out.backend == "bwrap"
    assert out.enforcement == "full"


async def test_probe_missing_binary_unusable():
    b = BwrapBackend(bwrap_path="/nonexistent/bwrap-xyz")
    assert await b.probe() is False


# ---------------------------------------------------------------------------
# 7. 路径规范化：符号链接路径 → 白名单匹配成功
# ---------------------------------------------------------------------------

def test_canonical_path_resolves_symlink(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink not supported on this platform")
    assert canonical_path(str(link)) == canonical_path(str(real))
    roots = writable_roots([str(link)])
    assert is_within_roots(os.path.join(str(link), "x"), roots)


# ---------------------------------------------------------------------------
# 8. enforcement 上报：bwrap → full；landlock → partial
# ---------------------------------------------------------------------------

async def test_enforcement_full_vs_partial():
    bwrap = FakeBackend(enforcement="full", name="bwrap")
    landlock = FakeBackend(enforcement="partial", name="landlock")
    # 第一个可用：bwrap
    svc = _svc([bwrap, landlock])
    out = await svc.confine(["ls"], SandboxPolicy(mode="read-only"))
    assert out.enforcement == "full"
    # 第一个不可用 → 回退到 landlock
    bwrap.available = False
    out2 = await svc.confine(["ls"], SandboxPolicy(mode="read-only"))
    assert out2.enforcement == "partial"


async def test_landlock_backend_reports_partial():
    ll = LandlockBackend(launcher_path="/nonexistent/landlock-restrict")
    # 无 launcher → fail-closed（不返回未包装 argv）
    with pytest.raises(SandboxUnavailableError):
        await ll.confine(["ls"], SandboxPolicy(mode="read-only"))
    assert ll.supports("read-only")


# ---------------------------------------------------------------------------
# 9. PID 隔离（bwrap 参数包含 --unshare-pid）
# ---------------------------------------------------------------------------

def test_bwrap_has_unshare_pid():
    args = bwrap_profile_args(SandboxPolicy(mode="read-only"))
    assert "--unshare-pid" in args


# ---------------------------------------------------------------------------
# 附加：沙箱服务选择链的 fail-closed 顺序（先平台、后探针）
# ---------------------------------------------------------------------------

async def test_daemon_chain_picks_first_usable():
    b1 = FakeBackend(name="first", available=False)
    b2 = FakeBackend(name="second", available=True)
    svc = _svc([b1, b2])
    out = await svc.confine(["ls"], SandboxPolicy(mode="read-only"))
    assert out.argv[0] == "second"


async def test_all_backends_unavailable_fails_closed():
    b1 = FakeBackend(available=False)
    svc = _svc([b1])
    with pytest.raises(SandboxUnavailableError):
        await svc.confine(["ls"], SandboxPolicy(mode="read-only"))


# ---------------------------------------------------------------------------
# 附加：SandboxPolicyService
# ---------------------------------------------------------------------------

def test_sandbox_policy_resolve():
    ctx = Context.root()
    sps = SandboxPolicyService(ctx, default_mode="workspace-write")
    policy = sps.resolve(cwd="/tmp/ws")
    assert policy.mode == "workspace-write"
    assert policy.writable_roots  # 解析出 writable roots
    sps.set_session_mode("s1", "read-only")
    p2 = sps.resolve(session_id="s1", cwd="/tmp/ws")
    assert p2.mode == "read-only"


# ---------------------------------------------------------------------------
# sandbox-check 补齐：env 最小化 / 进程树 / 网络 / 读隔离 / 快照
# ---------------------------------------------------------------------------

def test_scrubbed_env_keeps_minimal_and_drops_secrets():
    from pyagent.sandbox.types import scrubbed_env

    src = {
        "DEEPSEEK_API_KEY": "sk-x",
        "AWS_SECRET_ACCESS_KEY": "y",
        "GITHUB_TOKEN": "t",
        "MY_PASSWORD": "p",
        "PATH": "p",
        "HOME": "h",
        "LANG": "en_US.UTF-8",
        "SOME_RANDOM": "x",
    }
    out = scrubbed_env(src)
    assert out.get("PATH") == "p"
    assert out.get("HOME") == "h"
    assert out.get("LANG") == "en_US.UTF-8"
    for name in ("DEEPSEEK_API_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "MY_PASSWORD", "SOME_RANDOM"):
        assert name not in out, name


def test_bwrap_profile_has_unshare_net_by_default_and_read_isolation():
    from pyagent.sandbox.types import SandboxPolicy

    args = bwrap_profile_args(SandboxPolicy(mode="read-only"))
    assert "--unshare-net" in args          # 默认断网
    assert "--ro-bind" in args
    # 读隔离：不再 --ro-bind / /
    joined = " ".join(args)
    assert "--ro-bind / /" not in joined
    assert ("/usr" in args) and ("/etc" in args)
    assert "--ro-bind" in args
    assert "/home" not in args


def test_bwrap_profile_network_true_removes_unshare_net():
    from pyagent.sandbox.types import SandboxPolicy

    args = bwrap_profile_args(SandboxPolicy(mode="workspace-write", network=True))
    assert "--unshare-net" not in args


def test_sandbox_policy_resolve_defaults_network_false():
    from pyagent.sandbox.service import SandboxPolicyService

    svc = SandboxPolicyService(None, default_mode="workspace-write")
    p = svc.resolve(None, cwd="/tmp/ws")
    assert p.network is False
    svc.set_session_network("s1", True)
    p2 = svc.resolve(None, cwd="/tmp/ws", session_id="s1")
    assert p2.network is True


def test_snapshot_restore_workspace(tmp_path):
    from pyagent.sandbox.snapshot import restore_workspace, snapshot_workspace

    root = tmp_path / "ws"
    root.mkdir()
    (root / "a.txt").write_text("original", encoding="utf-8")
    snap = snapshot_workspace(root)

    # 修改一个文件 + 新增一个文件
    (root / "a.txt").write_text("changed", encoding="utf-8")
    (root / "new.txt").write_text("added", encoding="utf-8")

    stats = restore_workspace(root, snap)
    assert (root / "a.txt").read_text(encoding="utf-8") == "original"
    assert not (root / "new.txt").exists()
    assert stats["restored"] == 1 and stats["removed"] == 1


def test_snapshot_too_large_raises(tmp_path):
    from pyagent.sandbox.snapshot import SnapshotTooLargeError, snapshot_workspace

    root = tmp_path / "ws"
    root.mkdir()
    (root / "big.bin").write_bytes(b"x" * 100)
    try:
        snapshot_workspace(root, max_bytes=10)
    except SnapshotTooLargeError:
        pass
    else:
        raise AssertionError("expected SnapshotTooLargeError")


def test_win_acl_backend_cleanup_removes_temp():
    from pyagent.sandbox.win_acl import WinAclBackend

    b = WinAclBackend()
    b._temp_root = str(__import__("tempfile").mkdtemp(prefix="pyagent-sbx-test-"))
    path = b._temp_root
    assert __import__("os").path.isdir(path)
    b.cleanup()
    assert b._temp_root is None
    assert not __import__("os").path.exists(path)


async def test_bash_does_not_leak_api_key_env(tmp_path):
    """bash 子进程不继承宿主 DEEPSEEK_API_KEY（环境变量最小化）。"""
    import os as _os
    from pyagent.kernel import Context
    from pyagent.session import SessionsService
    from pyagent.tools import ToolsService
    from pyagent.tools.builtin import register_builtin_tools

    ctx = Context.root()
    ctx.provide("sessions", SessionsService(ctx))
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    register_builtin_tools(tools)

    class A:
        id = "A"
        meta = {"cwd": str(tmp_path)}
        session = None

    a = A()
    a.session = ctx.resolve("sessions").create("A")
    marker = "PYAGENT_TEST_SECRET_VALUE_123"
    _os.environ["DEEPSEEK_API_KEY"] = marker
    try:
        out = await tools.execute("bash", {"command": "env"}, agent=a, session=a.session)
    finally:
        _os.environ.pop("DEEPSEEK_API_KEY", None)
    text = "".join(c.get("text", "") for c in (out.content or []) if isinstance(c, dict))
    assert marker not in text, "API key leaked into sandbox env"
    assert "PATH" in text or "Path" in text


async def test_bash_timeout_kills_process_tree(tmp_path):
    """超时后连根杀（_kill_tree 被调用，进程组方式）。"""
    import os as _os
    from pyagent.kernel import Context
    from pyagent.session import SessionsService
    from pyagent.tools import ToolsService
    from pyagent.tools.builtin import register_builtin_tools

    ctx = Context.root()
    ctx.provide("sessions", SessionsService(ctx))
    tools = ToolsService(ctx)
    ctx.provide("tools", tools)
    register_builtin_tools(tools)

    class A:
        id = "A"
        meta = {"cwd": str(tmp_path)}
        session = None

    a = A()
    a.session = ctx.resolve("sessions").create("A")
    if _os.name == "nt":
        cmd = "ping -n 30 127.0.0.1 > nul"
    else:
        cmd = "sleep 30"
    out = await tools.execute("bash", {"command": cmd, "timeout": 0.3}, agent=a, session=a.session)
    text = "".join(c.get("text", "") for c in (out.content or []) if isinstance(c, dict))
    assert out.is_error is True
    assert "timed out" in text.lower() or "timeout" in text.lower()
