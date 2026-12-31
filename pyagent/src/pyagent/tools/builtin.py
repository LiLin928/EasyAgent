"""五个内置工具（验证流水线各段）。

| 工具 | 验证哪一段 |
|---|---|
| read_file | 基础执行、project_content |
| write_file | 写入 + (M7 先读后改) |
| bash | 沙箱、审批、is_concurrency_safe=False |
| glob | parallel 并发安全 |
| grep | 结果截断、additionalContexts |

**说明**：M7 会接入真正的 fs / sandbox 服务（fs/write-intent 等）；这里先用
pathlib / asyncio 子进程实现，保持最小可运行，并标注 M7 的接入点。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from pathlib import Path
from typing import Any

from .types import (
    ToolDefinition,
    ToolOutputDefinition,
    ToolRunContext,
)


def _text_block(text: str) -> dict[str, Any]:
    """构造一个文本内容块（{"type":"text","text":...}）。"""
    return {"type": "text", "text": text}


def _agent_cwd(run_ctx: Any) -> Path:
    """取本次工具调用的工作目录：agent.meta["cwd"] → 进程 cwd。"""
    agent = getattr(run_ctx, "agent", None)
    meta = getattr(agent, "meta", None) if agent is not None else None
    cwd = meta.get("cwd") if isinstance(meta, dict) else None
    return Path(cwd) if cwd else Path.cwd()


def _resolve_path(run_ctx: Any, raw: str) -> Path:
    """把工具参数里的路径解析为绝对路径（相对路径按 agent cwd）。"""
    p = Path(raw)
    return p if p.is_absolute() else _agent_cwd(run_ctx) / p


# ---------------------------------------------------------------------------
# read_file
# ---------------------------------------------------------------------------


async def _read_file_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """read_file 工具：读文件内容（不存在/是目录则抛错）。"""
    path = _resolve_path(run_ctx, args["path"])
    if not path.exists():
        raise FileNotFoundError(f"file not found: {path}")
    if path.is_dir():
        raise IsADirectoryError(f"is a directory: {path}")
    text = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
    return {"path": str(path), "content": text, "bytes": len(text)}


def _read_file_project(run_ctx: ToolRunContext, result: Any) -> list[Any]:
    """project_content：在 post-execute 之前安装可见内容。"""
    return [_text_block(result["content"])]


read_file_tool = ToolDefinition(
    name="read_file",
    description="Read a file's contents and return them as text.",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string", "description": "File path"}},
        "required": ["path"],
    },
    output=ToolOutputDefinition(
        schema={"type": "object", "properties": {"content": {"type": "string"}}},
        render=lambda args, value: [_text_block(value["content"])],
    ),
    execute=_read_file_exec,
    project_content=_read_file_project,
    is_concurrency_safe=lambda args: True,     # 只读 → 可并发
)


# ---------------------------------------------------------------------------
# write_file
# ---------------------------------------------------------------------------


async def _write_file_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """写文件：若 ctx.fs 可用 → 走 fs（先读后改 + CAS）；否则回退 pathlib。

    无 fs 服务时仍然按 ``sandbox_policy`` 做写边界检查（read-only 拒绝 / 工作区外拒绝），
    避免「没有 fs 服务就能写工作区外」的绕过（sandbox-check §2.2）。
    """
    path = _resolve_path(run_ctx, args["path"])
    content = args.get("content", "")
    ctx = getattr(run_ctx, "ctx", None)
    fs = ctx.try_resolve("fs") if ctx is not None else None

    if fs is not None:
        from pyagent.fs.types import FsError, FsTarget

        target = FsTarget(absolute_path=str(path.resolve()), display_path=str(path))
        # 先读（记录观测）；不存在则视为 absent。观测的 owner 要与 write_intent
        # 的 actor 一致（同一 session）——否则 intent 查不到“读过”→ 永远
        # createIfAbsent → 已存在文件时 FS_ALREADY_EXISTS。
        try:
            await fs.read(target, actor=run_ctx.session)
        except FsError:
            pass
        intent = fs.policy.write_intent(target, run_ctx.session)
        data = content.encode("utf-8")
        parent = path.parent
        if parent and not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        result = await fs.write(target, data, intent, agent=run_ctx.agent)
        return {"path": str(path), "written": result.written}

    # 无 fs 服务：仍做沙箱写边界检查（有 sandbox_policy 时）
    _check_write_boundary(ctx, run_ctx, path)

    # 回退：无 fs 服务时直接 pathlib（M5 行为）
    parent = path.parent
    if parent and not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_text, content, encoding="utf-8")
    return {"path": str(path), "written": len(content)}


def _check_write_boundary(ctx: Any, run_ctx: ToolRunContext, path: Path) -> None:
    """无 fs 服务时的写边界检查：read-only 拒绝；workspace-write 下工作区外拒绝。

    对应 ``fs/service.py::SandboxFsService._check_write`` 的兜底版本。
    """
    if ctx is None:
        return
    sp = ctx.try_resolve("sandbox_policy")
    if sp is None:
        return
    agent = getattr(run_ctx, "agent", None)
    cwd = str(_agent_cwd(run_ctx))
    try:
        policy = sp.resolve(agent, cwd=cwd)
    except Exception:  # noqa: BLE001
        return
    if policy.mode == "read-only":
        raise PermissionError(
            "[sandbox: file access denied under read-only mode]"
        )
    if policy.mode == "workspace-write":
        from pyagent.sandbox.types import is_within_roots

        roots = policy.writable_roots or (cwd,)
        if not is_within_roots(str(path), roots):
            raise PermissionError(
                f"[sandbox: file access denied under workspace-write mode] "
                f"path outside workspace: {path}"
            )


write_file_tool = ToolDefinition(
    name="write_file",
    description="Write content to a file (overwrites).",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
    },
    output=ToolOutputDefinition(
        schema={"type": "object"},
        render=lambda args, value: [_text_block(f"wrote {value['written']} bytes to {value['path']}")],
    ),
    execute=_write_file_exec,
    is_concurrency_safe=lambda args: False,    # 写 → 独占
)


# ---------------------------------------------------------------------------
# bash
# ---------------------------------------------------------------------------


async def _bash_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """执行命令：若有 ctx.sandbox / ctx.sandbox_policy → 改写 argv（沙箱）；否则直接 spawn。

    安全相关（sandbox-check 补齐）：
    - 环境变量：只传最小白名单（``scrubbed_env``），不继承宿主密钥；
    - 进程树：新进程组/会话；超时连根杀（killpg / taskkill /T）；
    - 资源：可选 RLIMIT_AS（默认 max_memory_mb=512）。
    """
    cmd = args["command"]
    timeout = args.get("timeout", 30)
    ctx = getattr(run_ctx, "ctx", None)

    argv: list[str] = ["bash", "-c", cmd] if os.name != "nt" else ["cmd", "/c", cmd]
    sandbox = ctx.try_resolve("sandbox") if ctx is not None else None
    policy_svc = ctx.try_resolve("sandbox_policy") if ctx is not None else None

    if sandbox is not None and policy_svc is not None:
        # 解析策略（mode + writable_roots）。cwd 优先取会话/agent 的，回退到进程 cwd
        from pyagent.sandbox.types import SandboxUnavailableError
        cwd = str(_agent_cwd(run_ctx))
        policy = policy_svc.resolve(run_ctx.agent, cwd=cwd)
        if policy.mode != "danger-full-access":
            try:
                confined = await sandbox.confine(argv, policy)
            except SandboxUnavailableError as exc:
                # fail-closed：沙箱不可用 → 不降级为无约束执行
                raise RuntimeError(f"[sandbox: unavailable] {exc}") from exc
            argv = list(confined.argv)

    env = _child_env(ctx)
    limits = _resource_limits(ctx)

    # 可选快照：开启时命令前 snapshot，失败/超时/异常时还原工作区（默认关闭）
    snapshot: Any = None
    workspace = str(_agent_cwd(run_ctx))
    if _snapshot_enabled(ctx):
        try:
            from pyagent.sandbox.snapshot import snapshot_workspace
            snapshot = snapshot_workspace(workspace)
        except Exception:  # noqa: BLE001
            snapshot = None

    cwd = workspace
    kwargs: dict[str, Any] = dict(
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
    )
    if os.name == "nt":
        kwargs["creationflags"] = getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
        preexec = _make_preexec(limits)
        if preexec is not None:
            kwargs["preexec_fn"] = preexec

    try:
        proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
    except FileNotFoundError as exc:
        # 不再回退 create_subprocess_shell：那会绕过沙箱包装（见 sandbox-check §2.2）
        raise RuntimeError(f"command executable not found: {argv[0]!r}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _kill_tree(proc)
        _restore_snapshot(snapshot, workspace)
        raise TimeoutError(f"command timed out after {timeout}s")
    except Exception:
        _restore_snapshot(snapshot, workspace)
        raise
    finally:
        # 正常结束后也清理残留的进程组成员（子进程可能留下后台常驻进程）
        try:
            await _reap_group(proc)
        except Exception:  # noqa: BLE001
            pass
    return_value = {
        "exit_code": proc.returncode,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"),
    }
    if proc.returncode not in (0, None):
        # 命令失败（非零退出）也按“失败还原”处理
        _restore_snapshot(snapshot, workspace)
    return return_value


def _snapshot_enabled(ctx: Any) -> bool:
    """是否开启进程内快照（默认关闭）。"""
    cfg = ctx.try_resolve("sandbox_config") if ctx is not None else None
    return bool(isinstance(cfg, dict) and cfg.get("snapshot"))


def _restore_snapshot(snapshot: Any, workspace: str) -> None:
    """失败/超时后按快照还原工作区（仅开启快照时）。"""
    if snapshot is None:
        return
    try:
        from pyagent.sandbox.snapshot import restore_workspace
        restore_workspace(workspace, snapshot)
    except Exception:  # noqa: BLE001
        pass


def _child_env(ctx: Any = None) -> dict[str, str]:
    """子进程环境：最小白名单（不继承宿主密钥）。"""
    cfg = ctx.try_resolve("sandbox_config") if ctx is not None else None
    if isinstance(cfg, dict) and cfg.get("scrub_env") is False:
        return dict(os.environ)
    try:
        from pyagent.sandbox.types import scrubbed_env
        return scrubbed_env()
    except Exception:  # noqa: BLE001
        return {"PATH": os.environ.get("PATH", "")}


def _resource_limits(ctx: Any = None) -> dict[str, int]:
    """资源上限配置：sandbox_config 优先，其次环境变量（默认 max_memory_mb=512）。"""
    out: dict[str, int] = {}
    cfg = ctx.try_resolve("sandbox_config") if ctx is not None else None
    mem: int | None = None
    if isinstance(cfg, dict):
        try:
            mem = int(cfg.get("max_memory_mb", 512))
        except (TypeError, ValueError):
            mem = 512
        cpu_cfg = cfg.get("max_cpu_seconds")
        if cpu_cfg:
            try:
                cpu = int(cpu_cfg)
                if cpu > 0:
                    out["max_cpu_seconds"] = cpu
            except (TypeError, ValueError):
                pass
    if mem is None:
        try:
            mem = int(os.environ.get("PYAGENT_MAX_MEMORY_MB", "512"))
        except ValueError:
            mem = 512
    if mem > 0:
        out["max_memory_mb"] = mem
    if "max_cpu_seconds" not in out:
        cpu_raw = os.environ.get("PYAGENT_MAX_CPU_SECONDS", "")
        if cpu_raw:
            try:
                cpu = int(cpu_raw)
                if cpu > 0:
                    out["max_cpu_seconds"] = cpu
            except ValueError:
                pass
    return out


def _make_preexec(limits: dict[str, int]) -> Any:
    """构造 preexec_fn：设置 RLIMIT_AS / RLIMIT_CPU（仅 POSIX）。"""
    if os.name == "nt" or not limits:
        return None

    def _apply() -> None:
        import resource

        mem = limits.get("max_memory_mb")
        if mem:
            try:
                resource.setrlimit(resource.RLIMIT_AS, (mem * 1024 * 1024, mem * 1024 * 1024))
            except Exception:  # noqa: BLE001
                pass
        cpu = limits.get("max_cpu_seconds")
        if cpu:
            try:
                resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            except Exception:  # noqa: BLE001
                pass

    return _apply


async def _kill_tree(proc: Any, *, grace: float = 1.0) -> None:
    """连根杀掉一个子进程（含它派生的孙子进程）。"""
    if proc is None:
        return
    try:
        if os.name == "nt":
            # Windows：先 CTRL_BREAK 再 taskkill /T /F（树杀）
            try:
                proc.send_signal(signal.SIGINT if _has_signal() else 0)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
                return
            except asyncio.TimeoutError:
                pass
            import subprocess as _sp
            try:
                await asyncio.to_thread(
                    _sp.run,
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    capture_output=True,
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
            except asyncio.TimeoutError:
                pass
        else:
            import signal as _sig
            try:
                os.killpg(os.getpgid(proc.pid), _sig.SIGTERM)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=grace)
            except asyncio.TimeoutError:
                try:
                    os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=grace)
                except asyncio.TimeoutError:
                    pass
    except Exception:  # noqa: BLE001
        pass


def _has_signal() -> bool:
    try:
        import signal  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


async def _reap_group(proc: Any) -> None:
    """正常结束后清理还活着的进程组成员（后台常驻进程）。"""
    if os.name == "nt" or proc is None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:  # noqa: BLE001
        return
    try:
        os.killpg(pgid, 0)      # 探测：还有成员存活
    except ProcessLookupError:
        return
    except Exception:  # noqa: BLE001
        return
    import signal as _sig
    try:
        os.killpg(pgid, _sig.SIGKILL)
    except Exception:  # noqa: BLE001
        pass


def _bash_render(args: Any, value: Any) -> list[Any]:
    """bash 工具的结果渲染：exit code + stdout + stderr。"""
    out = value.get("stdout", "")
    err = value.get("stderr", "")
    code = value.get("exit_code", 0)
    return [_text_block(f"exit={code}\nstdout:\n{out}\nstderr:\n{err}")]


bash_tool = ToolDefinition(
    name="bash",
    description="Run a shell command and return exit code, stdout, stderr.",
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout": {"type": "number"},
        },
        "required": ["command"],
    },
    output=ToolOutputDefinition(schema={"type": "object"}, render=_bash_render),
    execute=_bash_exec,
    is_concurrency_safe=lambda args: False,    # 命令 → 独占（除非声明安全）
    timeout_ms=30_000,
)


# ---------------------------------------------------------------------------
# glob
# ---------------------------------------------------------------------------


async def _glob_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """glob 工具：按 glob 匹配文件并排序。"""
    pattern = args.get("pattern", "*")
    root = _resolve_path(run_ctx, args.get("path", "."))
    matches = sorted(str(p) for p in root.glob(pattern))
    return {"matches": matches}


glob_tool = ToolDefinition(
    name="glob",
    description="Find files matching a glob pattern.",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
        },
        "required": ["pattern"],
    },
    output=ToolOutputDefinition(
        schema={"type": "object"},
        render=lambda args, value: [_text_block("\n".join(value["matches"]))],
    ),
    execute=_glob_exec,
    is_concurrency_safe=lambda args: True,     # 只读 → 并发安全
)


# ---------------------------------------------------------------------------
# grep
# ---------------------------------------------------------------------------

_GREP_TRUNCATE = 5000


async def _grep_exec(args: dict[str, Any], run_ctx: ToolRunContext) -> Any:
    """grep 工具：按正则搜索文件内容（最多 200 条命中）。"""
    import re

    pattern = args.get("pattern", "")
    root = _resolve_path(run_ctx, args.get("path", "."))
    hits: list[str] = []
    rx = re.compile(pattern)
    for p in sorted(root.rglob(args.get("glob", "*"))):
        if not p.is_file():
            continue
        try:
            for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{p}:{i}: {line}")
                    if len(hits) >= 200:
                        break
        except Exception:
            continue
        if len(hits) >= 200:
            break
    truncated = False
    total = sum(len(h) for h in hits)
    if total > _GREP_TRUNCATE:
        truncated = True
    return {"hits": hits, "truncated": truncated}


def _grep_render(args: Any, value: Any) -> list[Any]:
    """grep 结果渲染：拼接命中并按长度截断。"""
    text = "\n".join(value["hits"])
    if len(text) > _GREP_TRUNCATE:
        text = text[:_GREP_TRUNCATE] + "\n...(truncated)"
    return [_text_block(text)]


grep_tool = ToolDefinition(
    name="grep",
    description="Search file contents with a regex pattern.",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "glob": {"type": "string"},
        },
        "required": ["pattern"],
    },
    output=ToolOutputDefinition(schema={"type": "object"}, render=_grep_render),
    execute=_grep_exec,
    is_concurrency_safe=lambda args: True,
)


# ---------------------------------------------------------------------------
# 注册入口
# ---------------------------------------------------------------------------

BUILTIN_TOOLS = [read_file_tool, write_file_tool, bash_tool, glob_tool, grep_tool]


def register_builtin_tools(service: Any) -> list[Any]:
    """把五个内置工具注册到 ToolsService（global）。返回 disposers。"""
    disposers = []
    for tool in BUILTIN_TOOLS:
        try:
            disposers.append(service.register(tool))
        except Exception:
            # 已注册过（如重复 apply）→ 忽略
            pass
    return disposers
