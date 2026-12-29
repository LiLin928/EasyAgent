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
    """写文件：若 ctx.fs 可用 → 走 fs（先读后改 + CAS）；否则回退 pathlib。"""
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

    # 回退：无 fs 服务时直接 pathlib（M5 行为）
    parent = path.parent
    if parent and not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_text, content, encoding="utf-8")
    return {"path": str(path), "written": len(content)}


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
    """执行命令：若有 ctx.sandbox / ctx.sandbox_policy → 改写 argv（沙箱）；否则直接 spawn。"""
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

    cwd = str(_agent_cwd(run_ctx))
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
    except FileNotFoundError:
        # 允许回退到 shell
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError(f"command timed out after {timeout}s")
    return {
        "exit_code": proc.returncode,
        "stdout": stdout.decode("utf-8", errors="replace"),
        "stderr": stderr.decode("utf-8", errors="replace"),
    }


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
