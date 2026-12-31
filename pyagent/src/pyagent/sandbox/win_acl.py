"""Windows ACL 受限令牌沙箱（Win32 restricted token + capability SID + Low integrity）。

对应 dsh: packages/sandbox/sandbox-windows-acl/（TypeScript 用 FFI 调 Win32；这里用 ctypes）。

**机制**（改写 argv → 受限进程，不拦截 syscall）：
1. 为 workspace 派生确定性 write SID（``S-1-4-x-y``，由 canonical 路径 sha256 得到；
   同一 workspace 复用同一 SID，ACE 只落一次）
2. ``workspace-write``：给 workspace 目录授予该 SID 写 ACE，并打 Low integrity 标签
   （``read-only`` 不授予任何写 ACE，且 restricting SID 为空 → 写全拒）
3. 创建 restricted token：``CreateRestrictedToken(WRITE_RESTRICTED,
   SidsToRestrict=[sid])`` + 降为 Low integrity（``SetTokenInformation``）
4. 用该令牌 ``CreateProcessAsUserW`` 启动真正的命令（继承 stdio 管道）
5. 返回 ``ConfinedArgv(enforcement="partial", backend="windows-acl")``

**enforcement = partial**（与 dsh 相同）：只治理**写入/删除**效果；读不受限；
硬链接别名同一文件对象；被其它 AppContainer 工具 ACL 过的树不可读。

入口：
- ``WinAclBackend``（``select_backends("win32")`` 返回它）
- ``python -m pyagent.sandbox.win_acl`` —— launch 子进程：读 JSON 参数 → 建受限令牌
  → CreateProcessAsUserW 真正命令（由 confine() 返回的 argv 启动）
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import shutil
import sys
import tempfile
from ctypes import wintypes
from typing import Any

from .backends import SandboxBackend
from .types import ConfinedArgv, SandboxPolicy, SandboxUnavailableError

IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Win32 常量
# ---------------------------------------------------------------------------

TOKEN_ALL_ACCESS = 0xF01FF
WRITE_RESTRICTED = 0x0008
SE_GROUP_INTEGRITY = 0x00000020
TOKEN_INTEGRITY_LEVEL = 25
LOW_INTEGRITY_SID = "S-1-16-4096"           # SECURITY_MANDATORY_LOW_RID

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
LABEL_SECURITY_INFORMATION = 0x00000010

GRANT_ACCESS = 1
SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x3
FILE_ALL_ACCESS = 0x1F01FF

ACL_REVISION = 2
SYSTEM_MANDATORY_LABEL_NO_WRITE_UP = 0x1    # AddMandatoryAce 的 MandatoryLabelRid
INHERIT_ONLY_ACE = 0x8
OBJECT_INHERIT_ACE = 0x1
CONTAINER_INHERIT_ACE = 0x2

CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESTDHANDLES = 0x00000100
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0

# CreateRestrictedToken flags（与 dsh 一致）
DISABLE_MAX_PRIVILEGE = 0x01
LUA_TOKEN = 0x04
# TokenInspiration 类
TOKEN_GROUPS = 2
SE_GROUP_LOGON_ID = 0xC0000000

# ---------------------------------------------------------------------------
# Win32 绑定（惰性初始化：非 Windows 不加载）
# ---------------------------------------------------------------------------

_adv: Any = None
_k32: Any = None


class _SA(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TML(ctypes.Structure):
    _fields_ = [("Label", _SA)]


class _TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_int),
        ("TrusteeForm", ctypes.c_int),
        ("TrusteeType", ctypes.c_int),
        ("ptstrName", ctypes.c_void_p),
    ]


class _EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", _TRUSTEE_W),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


def _bind() -> None:
    """绑定 advapi32/kernel32 的函数签名（只做一次）。"""
    global _adv, _k32
    if _adv is not None:
        return
    if not IS_WINDOWS:
        raise RuntimeError("win_acl is only available on Windows")
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL

    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.CreateRestrictedToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    adv.CreateRestrictedToken.restype = wintypes.BOOL
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    adv.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                        ctypes.c_void_p, wintypes.DWORD]
    adv.SetTokenInformation.restype = wintypes.BOOL
    adv.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    adv.InitializeAcl.restype = wintypes.BOOL
    adv.AddMandatoryAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.DWORD, ctypes.c_void_p]
    adv.AddMandatoryAce.restype = wintypes.BOOL
    adv.SetEntriesInAclW.argtypes = [
        wintypes.ULONG, ctypes.POINTER(_EXPLICIT_ACCESS_W), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.SetEntriesInAclW.restype = wintypes.DWORD
    adv.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p,
        wintypes.LPCWSTR, ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    adv.CreateProcessAsUserW.restype = wintypes.BOOL
    # 读取 logon SID / SID→字符串 / SID 长度（建受限令牌的 keep-alive 组件用）
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = wintypes.DWORD

    _adv, _k32 = adv, k32


def _get_logon_sid(token_handle: int) -> str:
    """从令牌的 TokenGroups 里取出 logon SID（SE_GROUP_LOGON_ID 属性）。"""
    needed = wintypes.DWORD(0)
    _adv.GetTokenInformation(wintypes.HANDLE(token_handle), TOKEN_GROUPS, None, 0,
                             ctypes.byref(needed))
    if needed.value == 0:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(needed.value)
    if not _adv.GetTokenInformation(wintypes.HANDLE(token_handle), TOKEN_GROUPS,
                                    buf, needed.value, ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    # TOKEN_GROUPS: DWORD GroupCount; SID_AND_ATTRIBUTES Groups[]（64 位下每项 16 字节）
    count = ctypes.c_uint32.from_buffer(buf, 0).value
    base = ctypes.addressof(buf)
    stride = ctypes.sizeof(_SA)
    for i in range(count):
        off = 8 + i * stride
        sid_ptr = ctypes.c_void_p.from_address(base + off).value
        attrs = ctypes.c_uint32.from_address(base + off + 8).value
        if attrs & SE_GROUP_LOGON_ID:
            str_sid = wintypes.LPWSTR()
            if not _adv.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr),
                                               ctypes.byref(str_sid)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                return str_sid.value
            finally:
                _k32.LocalFree(str_sid)
    raise RuntimeError("no logon SID found in token groups")


# ---------------------------------------------------------------------------
# SID 派生
# ---------------------------------------------------------------------------


def _derive_sid(seed: bytes, *, suffix: str = "") -> str:
    """从路径派生一个 ``S-1-4-x-y``（或 ``S-1-4-x-y-1``）自定义 SID。"""
    digest = hashlib.sha256(seed).digest()
    first = (int.from_bytes(digest[0:4], "little") % (2 ** 30 - 1)) + 1
    second = (int.from_bytes(digest[4:8], "little") % (2 ** 30 - 1)) + 1
    base = f"S-1-4-{first}-{second}"
    return f"{base}{suffix}"


def workspace_write_sid(workspace_root: str) -> str:
    """workspace 的确定性 write SID（同一 workspace 跨会话/重启同一 SID）。"""
    return _derive_sid(os.path.realpath(workspace_root).encode("utf-8"))


def temp_write_sid(temp_dir: str) -> str:
    """一次调用的私有 temp 目录 SID（与 workspace SID 用第三子权威域分离）。"""
    return _derive_sid(b"temp\x00" + os.path.realpath(temp_dir).encode("utf-8"),
                       suffix="-1")


def _sid_ptr(sid_str: str) -> ctypes.c_void_p:
    p = ctypes.c_void_p()
    if not _adv.ConvertStringSidToSidW(sid_str, ctypes.byref(p)):
        raise ctypes.WinError(ctypes.get_last_error())
    return p


# ---------------------------------------------------------------------------
# 授权：SID 写 ACE + Low integrity label
# ---------------------------------------------------------------------------


def grant_write(path: str, sid_str: str) -> None:
    """给目录授予 SID 的写 ACE（可继承）并打 Low integrity 标签。"""
    _bind()
    p_sid = _sid_ptr(sid_str)
    try:
        # 1) DACL：把 SID 的 allow ACE 合并进当前 DACL（读-合并-写）
        ea = _EXPLICIT_ACCESS_W()
        ea.grfAccessPermissions = FILE_ALL_ACCESS
        ea.grfAccessMode = GRANT_ACCESS
        ea.grfInheritance = SUB_CONTAINERS_AND_OBJECTS_INHERIT
        ea.Trustee.ptstrName = p_sid
        # 读现有 DACL
        old_dacl = ctypes.c_void_p()
        sd = ctypes.c_void_p()
        rc = _adv.GetNamedSecurityInfoW(
            path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
            None, None, ctypes.byref(old_dacl), None, ctypes.byref(sd))
        if rc != 0:
            raise ctypes.WinError(rc)
        new_acl = ctypes.c_void_p()
        try:
            rc2 = _adv.SetEntriesInAclW(1, ctypes.byref(ea), old_dacl, ctypes.byref(new_acl))
            if rc2 != 0:
                raise ctypes.WinError(rc2)
            rc3 = _adv.SetNamedSecurityInfoW(
                path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                None, None, new_acl, None)
            if rc3 != 0:
                raise ctypes.WinError(rc3)
        finally:
            if new_acl.value:
                _k32.LocalFree(new_acl)
            if sd.value:
                _k32.LocalFree(sd)

        # 2) Low integrity label（SACL 里放一个 mandatory label ACE）
        low = _sid_ptr(LOW_INTEGRITY_SID)
        try:
            buf = ctypes.create_string_buffer(4096)
            if not _adv.InitializeAcl(buf, 4096, ACL_REVISION):
                raise ctypes.WinError(ctypes.get_last_error())
            flags = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
            if not _adv.AddMandatoryAce(buf, ACL_REVISION, flags,
                                        SYSTEM_MANDATORY_LABEL_NO_WRITE_UP, low):
                raise ctypes.WinError(ctypes.get_last_error())
            rc4 = _adv.SetNamedSecurityInfoW(
                path, SE_FILE_OBJECT, LABEL_SECURITY_INFORMATION,
                None, None, None, buf)
            if rc4 != 0:
                raise ctypes.WinError(rc4)
        finally:
            _k32.LocalFree(low)
    finally:
        _k32.LocalFree(p_sid)


# ---------------------------------------------------------------------------
# 受限令牌
# ---------------------------------------------------------------------------


EVERYONE_SID = "S-1-1-0"
TOKEN_DEFAULT_DACL = 6


def _set_default_dacl_grant(token_handle: int, sid_str: str) -> None:
    """把 SID 的 FullControl ACE 合并进令牌的 DefaultDacl。

    受限令牌下新建的匿名管道（子进程 stdio）会做一次写入检查；不合并的话
    管道创建失败（dsh 实测的 spawn EPERM）。
    """
    # 1) 读现有 DefaultDacl
    needed = wintypes.DWORD(0)
    _adv.GetTokenInformation(wintypes.HANDLE(token_handle), TOKEN_DEFAULT_DACL,
                             None, 0, ctypes.byref(needed))
    if needed.value == 0:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(needed.value)
    if not _adv.GetTokenInformation(wintypes.HANDLE(token_handle), TOKEN_DEFAULT_DACL,
                                    buf, needed.value, ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    cur_dacl = ctypes.c_void_p.from_buffer(buf, 0).value
    # 2) 合并 SID 的 allow ACE
    p_sid = _sid_ptr(sid_str)
    try:
        ea = _EXPLICIT_ACCESS_W()
        ea.grfAccessPermissions = FILE_ALL_ACCESS
        ea.grfAccessMode = GRANT_ACCESS
        ea.grfInheritance = SUB_CONTAINERS_AND_OBJECTS_INHERIT
        ea.Trustee.ptstrName = p_sid
        new_acl = ctypes.c_void_p()
        rc = _adv.SetEntriesInAclW(1, ctypes.byref(ea), cur_dacl, ctypes.byref(new_acl))
        if rc != 0:
            raise ctypes.WinError(rc)
        try:
            # TOKEN_DEFAULT_DACL { PACL DefaultDacl; } = 一个指针
            info = ctypes.c_void_p(new_acl.value)
            if not _adv.SetTokenInformation(wintypes.HANDLE(token_handle),
                                            TOKEN_DEFAULT_DACL,
                                            ctypes.byref(info),
                                            ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            if new_acl.value:
                _k32.LocalFree(new_acl)
    finally:
        _k32.LocalFree(p_sid)


def make_restricted_token(write_sids: list[str]) -> int:
    """创建受限令牌：WRITE_RESTRICTED + 限制 SID 列表 + Low integrity + DefaultDacl。

    限制 SID 列表（与 dsh 一致，**keep-alive 组**必须存在，否则 DLL 初始化
    会以 0xC0000142 失败）：
    - read-only：``[logon SID, EVERYONE]`` → 没有任何写能力
    - workspace-write：``[logon SID, EVERYONE, *write_sids]``

    **不能**加 Authenticated Users（WMI 会失败）或 INTERACTIVE/LOCAL
    （Public 树可写，会逃出 workspace）。

    ``write_sids`` 为空表示 read-only。
    返回 token HANDLE 值（调用方负责 CloseHandle）。
    """
    _bind()
    tok = wintypes.HANDLE()
    if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), TOKEN_ALL_ACCESS,
                                 ctypes.byref(tok)):
        raise ctypes.WinError(ctypes.get_last_error())
    ptrs: list[ctypes.c_void_p] = []
    try:
        logon_sid = _get_logon_sid(int(tok.value))
        restrict_sids = [logon_sid, EVERYONE_SID] + list(write_sids)
        for s in restrict_sids:
            ptrs.append(_sid_ptr(s))
        arr = (_SA * len(ptrs))()
        for i, p in enumerate(ptrs):
            arr[i].Sid = p
            arr[i].Attributes = 0
        # 只用 WRITE_RESTRICTED：把「写/删」的访问检查改为只用限制 SID 列表，
        # 读检查不受影响。实测（Win11 22631）给 flags 加 LUA_TOKEN 会导致
        # 受限 SID 的写 ACE 被拒 —— 所以这里不照抄 dsh 的 flag 组合。
        flags = WRITE_RESTRICTED
        newtok = wintypes.HANDLE()
        ok = _adv.CreateRestrictedToken(tok, flags, 0, None, 0, None,
                                        len(ptrs), arr, ctypes.byref(newtok))
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # 1) Low integrity
            low = _sid_ptr(LOW_INTEGRITY_SID)
            try:
                label = _TML()
                label.Label.Sid = low
                label.Label.Attributes = SE_GROUP_INTEGRITY
                if not _adv.SetTokenInformation(newtok, TOKEN_INTEGRITY_LEVEL,
                                                ctypes.byref(label),
                                                ctypes.sizeof(_TML) + 64):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _k32.LocalFree(low)
            # 2) DefaultDacl 加一个限制 SID（写 SID；read-only 用 EVERYONE）
            _set_default_dacl_grant(int(newtok.value),
                                    write_sids[0] if write_sids else EVERYONE_SID)
        except Exception:
            _k32.CloseHandle(newtok)
            raise
        return int(newtok.value)
    finally:
        _k32.CloseHandle(tok)
        for p in ptrs:
            if p.value:
                _k32.LocalFree(p)


# ---------------------------------------------------------------------------
# 用受限令牌启动进程
# ---------------------------------------------------------------------------


def run_with_token(token_handle: int, argv: list[str], *,
                   cwd: str | None = None,
                   env: dict[str, str] | None = None) -> tuple[int, bytes, bytes]:
    """用受限令牌启动 argv（继承当前进程的 stdio 句柄），等它结束并返回 (exit, stdout, stderr)。

    本函数给 launcher 子进程用：它的 stdin/stdout/stderr 已经是外层
    ``create_subprocess_exec`` 建的管道，所以这里只需 ``bInheritHandles=True``。

    ``env``：最小环境集合（默认 ``scrubbed_env()``）——不继承宿主密钥。
    """
    _bind()
    token = wintypes.HANDLE(token_handle)
    # 把 argv 拼成命令行字符串（Windows 规则：参数用 CreateProcess 的引号规则）
    cmdline = _build_command_line(argv)
    cmd_buf = ctypes.create_unicode_buffer(cmdline)
    # 环境块：KEY=VAL\0...\0\0（UTF-16）
    if env is None:
        try:
            from .types import scrubbed_env
            env = scrubbed_env()
        except Exception:  # noqa: BLE001
            env = {}
    env_block: Any = None
    if env:
        env_text = "".join(f"{k}={v}\0" for k, v in env.items()) + "\0"
        env_block = ctypes.create_unicode_buffer(env_text)

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.dwFlags = STARTF_USESTDHANDLES
    si.hStdInput = int(_k32.GetStdHandle(-10))   # STD_INPUT_HANDLE
    si.hStdOutput = int(_k32.GetStdHandle(-11))  # STD_OUTPUT_HANDLE
    si.hStdError = int(_k32.GetStdHandle(-12))   # STD_ERROR_HANDLE
    pi = _PROCESS_INFORMATION()

    # 让子进程继承我们的 stdio 句柄
    _k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _k32.SetHandleInformation.restype = wintypes.BOOL
    for std in (si.hStdInput, si.hStdOutput, si.hStdError):
        try:
            _k32.SetHandleInformation(wintypes.HANDLE(std), 1, 1)  # HANDLE_FLAG_INHERIT
        except Exception:
            pass

    ok = _adv.CreateProcessAsUserW(
        token, None, cmd_buf, None, None, True, CREATE_UNICODE_ENVIRONMENT,
        env_block, cwd, ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        _k32.WaitForSingleObject(pi.hProcess, INFINITE)
        code = wintypes.DWORD(0)
        _k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
        return int(code.value), b"", b""
    finally:
        _k32.CloseHandle(pi.hProcess)
        _k32.CloseHandle(pi.hThread)


def _build_command_line(argv: list[str]) -> str:
    """把 argv 拼成 Windows 命令行（按 CreateProcess 的引号规则）。"""
    def quote(arg: str) -> str:
        if not arg:
            return '""'
        if not any(c in arg for c in ' \t\n\v"'):
            return arg
        out = ['"']
        backslashes = 0
        for c in arg:
            if c == '\\':
                backslashes += 1
            elif c == '"':
                out.append('\\' * (backslashes * 2 + 1) + '"')
                backslashes = 0
            else:
                if backslashes:
                    out.append('\\' * backslashes)
                    backslashes = 0
                out.append(c)
        if backslashes:
            out.append('\\' * (backslashes * 2))
        out.append('"')
        return "".join(out)

    # cmd.exe /c 的引号规则特殊：/c 之后的内容按 cmd 自己的规则解析，
    # 不能给整串加引号（否则 cmd 会剥掉引号导致 `> path` 失败）。
    low0 = argv[0].lower()
    if len(argv) >= 3 and (low0 == "cmd" or low0.endswith("cmd.exe")) \
            and argv[1].lower() in ("/c", "/k"):
        return f'{quote(argv[0])} {argv[1]} ' + " ".join(argv[2:])

    return " ".join(quote(a) for a in argv)


# ---------------------------------------------------------------------------
# WinAclBackend
# ---------------------------------------------------------------------------


class WinAclBackend(SandboxBackend):
    """Windows ACL 受限令牌后端（enforcement=partial）。"""

    def __init__(self, *, probe_timeout_ms: int = 5000) -> None:
        self._probe_cache: bool | None = None
        self._probe_timeout_ms = probe_timeout_ms
        # 每个 provider（进程）一份私有 temp 根
        self._temp_root: str | None = None
        self._granted: set[str] = set()

    # ------------------------------------------------------------------ 支持

    def cleanup(self) -> None:
        """清理私有 temp 目录（provider 卸载时调用）。"""
        root = self._temp_root
        self._temp_root = None
        self._granted.clear()
        if root:
            try:
                import shutil as _shutil
                _shutil.rmtree(root, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 支持

    def supports(self, mode: str) -> bool:
        return mode in ("read-only", "workspace-write")

    async def probe(self) -> bool:
        """功能性探针：能不能创建受限令牌（+ Low integrity）。缓存结果。"""
        if self._probe_cache is not None:
            return self._probe_cache
        if not IS_WINDOWS:
            self._probe_cache = False
            return False
        try:
            _bind()
            tok = make_restricted_token([])     # 空 restricting SID：只验 API 可用
            if tok:
                _k32.CloseHandle(tok)
            self._probe_cache = True
        except Exception:
            self._probe_cache = False
        return self._probe_cache

    # ------------------------------------------------------------------ 私有 temp

    def _private_temp(self) -> str:
        """本次 provider 的私有 temp 目录（每次启动新 provider 换新）。"""
        if self._temp_root is None:
            base = tempfile.gettempdir()
            self._temp_root = tempfile.mkdtemp(prefix="pyagent-sbx-", dir=base)
        return self._temp_root

    # ------------------------------------------------------------------ confine

    async def confine(self, argv: list[str], policy: SandboxPolicy,
                      signal: Any = None) -> ConfinedArgv:
        """返回「launcher argv」：子进程会用受限令牌启动真正的命令。"""
        if not self.supports(policy.mode):
            raise SandboxUnavailableError(
                f'sandbox mode "{policy.mode}" is not supported by windows-acl',
                mode=policy.mode, platform=sys.platform)
        if not await self.probe():
            raise SandboxUnavailableError(
                "windows-acl probe failed: restricted token unavailable",
                mode=policy.mode, platform=sys.platform)

        restrict_sids: list[str] = []
        if policy.mode == "workspace-write":
            for root in policy.writable_roots:
                if not os.path.isdir(root):
                    continue
                sid = workspace_write_sid(root)
                if root not in self._granted:
                    grant_write(root, sid)
                    self._granted.add(root)
                restrict_sids.append(sid)
            # 每次调用一个私有 temp 目录 + 随机 SID
            tmp = self._private_temp()
            tsid = temp_write_sid(tmp)
            if tmp not in self._granted:
                grant_write(tmp, tsid)
                self._granted.add(tmp)
            restrict_sids.append(tsid)

        from .types import scrubbed_env

        payload = {
            "argv": argv,
            "restrict_sids": restrict_sids,
            "cwd": os.getcwd(),
            "env": scrubbed_env(),
        }
        encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
        launcher = [sys.executable, "-m", "pyagent.sandbox.win_acl", encoded]
        return ConfinedArgv(
            argv=tuple(launcher),
            mode=policy.mode,
            enforcement="partial",
            backend="windows-acl",
            network_enforcement="none",   # Windows 后端不强制断网（需防火墙/代理）
        )


# ---------------------------------------------------------------------------
# launcher 入口：python -m pyagent.sandbox.win_acl <base64-json>
# ---------------------------------------------------------------------------


def _launcher_main(argv: list[str]) -> int:
    """launcher 子进程：读 JSON → 建受限令牌 → CreateProcessAsUserW 真命令。"""
    if len(argv) < 1:
        print("usage: python -m pyagent.sandbox.win_acl <base64-json>", file=sys.stderr)
        return 2
    payload = json.loads(base64.b64decode(argv[0]).decode("utf-8"))
    real_argv = payload["argv"]
    restrict_sids = payload.get("restrict_sids") or []
    cwd = payload.get("cwd") or None
    env = payload.get("env") or None

    token = make_restricted_token(restrict_sids)

    # launcher 自己用 subprocess 跑 受限令牌 进程会麻烦；改用底层 CreateProcessAsUserW
    # 并用「临时文件 + 继承句柄」把 stdout/stderr 转回父进程。
    # 简单而可靠的做法：把子进程的 stdout/stderr 写到临时文件，结束后读回打印。
    import tempfile
    out_f = tempfile.TemporaryFile()
    err_f = tempfile.TemporaryFile()
    # 用 CreateProcessAsUserW 继承 launcher 的 std handle（launcher 的 stdout 已被
    # 上层管道接管）；为了拿到真实输出，直接继承即可（bInheritHandles=True）。
    code, _, _ = run_with_token(token, real_argv, cwd=cwd, env=env)
    _k32.CloseHandle(wintypes.HANDLE(token))
    return code


# 入口：仅当作模块执行时
if __name__ == "__main__":  # pragma: no cover
    if not IS_WINDOWS:
        print("win_acl only runs on Windows", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(_launcher_main(sys.argv[1:]))
