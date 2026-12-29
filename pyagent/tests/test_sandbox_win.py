"""Windows ACL 受限令牌沙箱测试（仅 Windows 上运行，其它平台 skip）。

对应 specs/08-sandbox.md 的 Windows 后端（M9.5）：
- 探针可用
- read-only：写被拒
- workspace-write：写工作区 OK；写工作区外被拒；写私有 temp OK
- 受限令牌实际生效（运行 `whoami /groups` 之类可观察）
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

from pyagent.sandbox.win_acl import (  # noqa: E402
    WinAclBackend,
    _build_command_line,
    temp_write_sid,
    workspace_write_sid,
)
from pyagent.sandbox.types import ConfinedArgv, SandboxPolicy  # noqa: E402


async def _run(backend: WinAclBackend, argv: list[str], policy: SandboxPolicy):
    confined = await backend.confine(argv, policy)
    p = await asyncio.create_subprocess_exec(
        *confined.argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await p.communicate()
    return p.returncode, out, err


# ---------------------------------------------------------------------------
# 探针 / 接入
# ---------------------------------------------------------------------------

async def test_win_acl_probe_and_select():
    b = WinAclBackend()
    assert await b.probe() is True
    assert b.supports("read-only") and b.supports("workspace-write")
    assert not b.supports("danger-full-access")


def test_win_acl_sid_derivation_is_deterministic():
    p = os.path.realpath(tempfile.gettempdir())
    assert workspace_write_sid(p) == workspace_write_sid(p)
    assert workspace_write_sid(p).startswith("S-1-4-")
    assert temp_write_sid(p).endswith("-1")
    assert workspace_write_sid(p) != temp_write_sid(p)


def test_build_command_line_handles_cmd_c():
    """cmd /c 后内容不加引号（否则 cmd 剥引号导致重定向失败）。"""
    line = _build_command_line(["cmd", "/c", 'echo hi > "D:\\x\\y.txt"'])
    assert line.startswith("cmd /c ")
    assert 'echo hi > "D:\\x\\y.txt"' in line


async def test_confine_returns_windows_acl_enforcement_partial():
    b = WinAclBackend()
    ws = tempfile.mkdtemp(prefix="wsbox-")
    try:
        c = await b.confine(["cmd", "/c", "echo hi"],
                            SandboxPolicy(mode="workspace-write",
                                          writable_roots=(os.path.realpath(ws),)))
        assert isinstance(c, ConfinedArgv)
        assert c.backend == "windows-acl"
        assert c.enforcement == "partial"
        # launcher argv：sys.executable -m pyagent.sandbox.win_acl <payload>
        assert c.argv[0] == sys.executable
        assert "pyagent.sandbox.win_acl" in c.argv
    finally:
        shutil.rmtree(ws, ignore_errors=True)


# ---------------------------------------------------------------------------
# 真实受限执行
# ---------------------------------------------------------------------------

async def test_read_only_denies_write():
    b = WinAclBackend()
    ws = tempfile.mkdtemp(prefix="wsbox-")
    target = os.path.join(ws, "ro.txt")
    try:
        rc, out, err = await _run(
            b, ["cmd", "/c", f'echo hi > "{target}"'],
            SandboxPolicy(mode="read-only"))
        assert rc != 0
        assert not os.path.exists(target)
    finally:
        shutil.rmtree(ws, ignore_errors=True)


async def test_workspace_write_allows_inside_and_denies_outside():
    b = WinAclBackend()
    ws = tempfile.mkdtemp(prefix="wsbox-")
    outside = tempfile.mkdtemp(prefix="outside-")
    inside_file = os.path.join(ws, "in.txt")
    outside_file = os.path.join(outside, "out.txt")
    pol = SandboxPolicy(mode="workspace-write", writable_roots=(os.path.realpath(ws),))
    try:
        rc, out, err = await _run(b, ["cmd", "/c", f'echo hi > "{inside_file}"'], pol)
        assert rc == 0, err.decode("gbk", "replace")
        assert os.path.exists(inside_file)

        rc2, out2, err2 = await _run(b, ["cmd", "/c", f'echo hi > "{outside_file}"'], pol)
        assert rc2 != 0
        assert not os.path.exists(outside_file)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(outside, ignore_errors=True)


async def test_workspace_write_allows_private_temp():
    b = WinAclBackend()
    ws = tempfile.mkdtemp(prefix="wsbox-")
    pol = SandboxPolicy(mode="workspace-write", writable_roots=(os.path.realpath(ws),))
    try:
        tmp = b._private_temp()
        target = os.path.join(tmp, "t.txt")
        rc, out, err = await _run(b, ["cmd", "/c", f'echo hi > "{target}"'], pol)
        assert rc == 0, err.decode("gbk", "replace")
        assert os.path.exists(target)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
        tmp = b._temp_root
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


async def test_stdout_is_captured():
    b = WinAclBackend()
    ws = tempfile.mkdtemp(prefix="wsbox-")
    try:
        pol = SandboxPolicy(mode="workspace-write", writable_roots=(os.path.realpath(ws),))
        rc, out, err = await _run(b, ["cmd", "/c", "echo hello-sandbox"], pol)
        assert rc == 0
        assert b"hello-sandbox" in out
    finally:
        shutil.rmtree(ws, ignore_errors=True)


async def test_restricted_token_is_actually_low_integrity():
    """受限令牌下 `whoami /groups` 显示 Medium 强制标签被移除/降为 Low。"""
    b = WinAclBackend()
    ws = tempfile.mkdtemp(prefix="wsbox-")
    try:
        pol = SandboxPolicy(mode="workspace-write", writable_roots=(os.path.realpath(ws),))
        # 用绝对路径避开 PATH 上的其它 whoami（如 cygwin/dsh-ops 的）
        rc, out, err = await _run(
            b, ["cmd", "/c", r"C:\Windows\System32\whoami.exe /groups"], pol)
        text = out.decode("gbk", "replace") + err.decode("gbk", "replace")
        # 在受限令牌 + Low integrity 下，whoami 的输出里应出现 Low 或不含"Medium Mandatory Level"
        assert rc == 0
        assert ("Low Mandatory Level" in text) or (" Mandatory Label" in text and "Low" in text) or ("S-1-16-4096" in text)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
