"""pyagent 命令行入口（python -m pyagent.cli）。

子命令/选项：
- ``--dump-config``  打印层叠后的配置（与 boot 同一代码路径）
- ``--web``          启动 Web 服务（默认）：boot base(+sandbox+web) → 创建 agent → uvicorn
- ``--task TEXT``    一次性无 Web 运行（headless）：发给 agent，打印回答后退出
- ``--model`` / ``--provider`` / ``--port`` / ``--host``
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

BUNDLES_DIR = Path(__file__).resolve().parent / "config" / "bundles"


def _bundles(*names: str):
    """把 bundle 名映射为 BundleSpec（指向 config/bundles/<name>.yml）。"""
    from pyagent.config import BundleSpec
    return [BundleSpec(n, str(BUNDLES_DIR / f"{n}.yml")) for n in names]


def _boot_bundles(names: tuple[str, ...]):
    """按 bundle 名 boot 并返回结果。"""
    from pyagent.config import BootOptions, boot
    return boot(BootOptions(bundles=_bundles(*names)))


def cmd_dump_config() -> int:
    """打印层叠后的配置（与 boot 同一 compose 路径）。"""
    from pyagent.config import BootOptions, compose, dump_config
    composed = compose(BootOptions(bundles=_bundles("base", "sandbox", "web")))
    sys.stdout.write(dump_config(composed))
    return 0


def _configure_logging() -> Path:
    """配置 logging：控制台 + pyagent/pyagent.log（当前目录）。

    返回日志文件路径。`PYAGENT_LOG_LEVEL` 可覆盖级别（默认 INFO）。
    """
    import logging

    log_path = Path.cwd() / "pyagent.log"
    level = getattr(logging, os.environ.get("PYAGENT_LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_path, encoding="utf-8"),
        ],
        force=True,
    )
    return log_path


async def cmd_run(args: argparse.Namespace) -> int:
    """boot → 创建 agent → 运行（web 或 headless task）。"""
    from pyagent.agent import AgentOptions, CreateAgentOptions
    from pyagent.llm import TextBlock, UserMessage

    log_path = _configure_logging()

    bundles = ("base", "sandbox", "web") if args.web else ("base", "sandbox")
    result = _boot_bundles(bundles)
    ctx = result.ctx
    if result.failed:
        for entry, exc in result.failed:
            print(f"[boot] failed: {entry.id}: {exc}", file=sys.stderr)

    model = args.model or os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    provider = args.provider or os.environ.get("DEEPSEEK_PROVIDER", "deepseek")

    if args.task:
        # headless：单 agent（main），带 --model 覆盖
        handle = ctx.agents.create(CreateAgentOptions(
            session_id="main",
            options=AgentOptions(provider=provider, model=model,
                                 max_parallel_tool_calls=4),
        ))
        agent = handle.agent
        agent.followup(UserMessage(content=(TextBlock(text=args.task),)))
        for _ in range(240):
            await asyncio.sleep(0.25)
            if agent.status == "idle" and any(e.type == "turn/end" for e in agent.session.log):
                break
        msgs = agent.session.derive_messages()
        last = msgs[-1] if msgs else None
        if last is not None:
            texts = [getattr(b, "text", "") for b in last.content
                     if getattr(b, "type", "") == "text"]
            print("\n".join(texts) or str(last.content))
        return 0

    # web 模式：项目模式（--project id=path）或旧的单 workspace（A/B）
    from pyagent.agent_profiles import build_agents, dispose_agents
    project_handles: list[Any] = []
    handles: dict[str, Any] = {}
    projects_svc = ctx.try_resolve("projects")
    specs = list(getattr(args, "project", None) or [])
    if specs and projects_svc is not None:
        # 解析 --project id=path（可重复）；id 若已存在则跳过（同路径复用）
        for spec in specs:
            if "=" in spec:
                pid, root = spec.split("=", 1)
                pid = pid.strip()
                root = root.strip()
            else:
                pid, root = "", spec.strip()
            if not root:
                continue
            existing_ids = {p.id for p in projects_svc.list()}
            created = projects_svc.create(root)
            # 若用户指定了 id 且与自增不同 → 以自增 id 为准（不覆盖）；仅记录日志
            _ = (pid, created)
        ctx.web_server.runtime.set_session_id("p1/A")   # 默认会话：第一个项目的 A
        ctx.web_server.runtime._projects_mode = True     # 标记：多项目模式（路由按 project 解析）
    else:
        workspace = Path(args.workspace or "./workspace").resolve()
        handles = build_agents(ctx, workspace=workspace)
        ctx.web_server.runtime.set_session_id("A")     # 默认会话 = A

    # web 模式：起 uvicorn
    ws = ctx.web_server
    ws.config = type(ws.config)(host=args.host or ws.config.host,
                                port=args.port or ws.config.port,
                                agent_id=ws.config.agent_id,
                                web_dist=ws.config.web_dist)
    from pyagent.server.service import LOOPBACK_HOSTS
    if ws.config.host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"pyagent only serves on loopback; refusing to bind {ws.config.host}")
    url = await ws.start()
    print(f"[pyagent] web UI at {url} (agents=A,B model={model})", flush=True)
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await ws.stop()
        await dispose_agents(handles)
        if projects_svc is not None:
            try:
                await projects_svc.dispose_all()
            except Exception:  # noqa: BLE001
                pass
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：解析参数并分发到 dump-config / task / web。"""
    p = argparse.ArgumentParser(prog="pyagent", description="pyagent CLI")
    p.add_argument("--dump-config", action="store_true", help="打印层叠后的配置")
    p.add_argument("--web", action="store_true", help="启动 Web 服务（默认）")
    p.add_argument("--task", default=None, help="一次性任务（headless）")
    p.add_argument("--model", default=None)
    p.add_argument("--provider", default=None)
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--workspace", default=None,
                   help="多智能体工作区根目录（默认 ./workspace，含 A/ B/ 子目录）")
    p.add_argument("--project", action="append", default=None, metavar="[ID=]PATH",
                   help="多项目：--project p1=D:/proj/a（可重复；省略 ID 则自动分配 p1/p2…）")
    p.add_argument("--debug", action="store_true",
                   help="启动 debugpy 监听 127.0.0.1:5678（配合 VS Code 的 attach 配置）")
    args = p.parse_args(argv)

    if args.debug:
        _enable_debugpy(args)

    if args.dump_config:
        return cmd_dump_config()
    if args.task:
        return asyncio.run(cmd_run(args))
    # 默认：web
    args.web = True
    return asyncio.run(cmd_run(args))


def _enable_debugpy(args: argparse.Namespace) -> None:
    """--debug：开 debugpy 监听（默认 127.0.0.1:5678），等 VS Code attach。

    端口可用 ``PYAGENT_DEBUG_PORT`` 覆盖；``PYAGENT_DEBUG_WAIT=0`` 时不等客户端。
    """
    import debugpy

    port = int(os.environ.get("PYAGENT_DEBUG_PORT", "5678"))
    debugpy.listen(("127.0.0.1", port))
    print(f"[pyagent] debugpy listening on 127.0.0.1:{port} — "
          f"attach with VS Code 'pyagent: attach (web)'", flush=True)
    if os.environ.get("PYAGENT_DEBUG_WAIT", "1") != "0":
        debugpy.wait_for_client()


if __name__ == "__main__":
    raise SystemExit(main())
