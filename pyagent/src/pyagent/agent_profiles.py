"""智能体档案（方案 1：多智能体 A/B）。

一个大档案 = 一个「角色」：模型、工作目录、工具白名单、系统提示角色段。
``build_agents(ctx, workspace)`` 负责把档案变成真正创建的 agent，并做三件
当前 ``AgentRegistry.create`` 不会自动做的事：

1. 工具可见性：``agent.ctx.tools.restrict(allow=...)``（scoped 层，按 agent 隔离）
2. 系统提示：``system_prompt.section(..., scope=agent)``（scoped 段落，同名遮蔽 global）
3. 工作目录：``meta["cwd"]``（sandbox_policy / fs / builtin / skill 统一读它）

对应 dsh 的「agent preset / standing composition」（简化版：进程内硬编码两份档案）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentProfile:
    """一份智能体档案。"""

    id: str
    model: str
    cwd: str                                   # 相对 workspace 的子目录名
    allow: tuple[str, ...] = ()                # 可见工具白名单（空 = 不过滤）
    deny: tuple[str, ...] = ()
    role_prompt: str = ""                      # 系统提示里的角色段
    max_parallel_tool_calls: int = 4


PROFILES: tuple[AgentProfile, ...] = (
    AgentProfile(
        id="A",
        model="deepseek-chat",
        cwd="A",
        allow=("read_file", "write_file", "glob", "grep", "skill", "create_skill",
               "exit_plan_mode", "subagent", "send_message", "interrupt_agent", "list_agents"),
        role_prompt=(
            "你是文档/文件智能体（A）。你负责把内容整理成文档文件："
            "使用 read_file / write_file / glob / grep 读写文件；"
            "需要并行处理子任务时用 subagent 委派（send_message / interrupt_agent / list_agents 控制）。"
            "不要写代码、不要执行命令（你没有 bash 工具）。"
        ),
    ),
    AgentProfile(
        id="B",
        model="deepseek-reasoner",
        cwd="B",
        allow=("read_file", "write_file", "bash", "glob", "grep", "skill", "create_skill", "exit_plan_mode"),
        role_prompt=(
            "你是编码智能体（B）。你负责编写、修改、调试代码："
            "可以使用 bash 执行命令，使用 read_file / write_file 读写文件。"
        ),
    ),
)


def profile_by_id(profile_id: str) -> AgentProfile | None:
    """按 id 取档案（找不到 None）。"""
    for p in PROFILES:
        if p.id == profile_id:
            return p
    return None


def build_agents(ctx: Any, *, workspace: Path,
                 profiles: tuple[AgentProfile, ...] | None = None) -> dict[str, Any]:
    """按档案列表创建 agent，返回 {id: AgentHandle}。

    - 建 ``<workspace>/<profile.cwd>`` 目录（meta["cwd"] 入 agent.meta）
    - ``agent.ctx.tools.restrict(allow=..., deny=...)``（仅当 allow/deny 非空）
    - ``system_prompt.section(PromptSection(...), scope=agent)``（仅当 role_prompt 非空）
    """
    from pyagent.agent.types import AgentOptions, CreateAgentOptions
    from pyagent.prompt.types import PromptSection

    workspace = Path(workspace)
    handles: dict[str, Any] = {}
    for p in (profiles if profiles is not None else PROFILES):
        cwd = (workspace / p.cwd).resolve()
        cwd.mkdir(parents=True, exist_ok=True)
        handle = ctx.agents.create(CreateAgentOptions(
            session_id=p.id,
            meta={"cwd": str(cwd), "role": p.id},
            options=AgentOptions(
                provider="deepseek",
                model=p.model,
                max_parallel_tool_calls=p.max_parallel_tool_calls,
            ),
        ))
        agent = handle.agent

        # ① 工具可见性（scoped restriction，只影响这个 agent）
        if p.allow or p.deny:
            try:
                agent.ctx.tools.restrict(
                    allow=list(p.allow) or None,
                    deny=list(p.deny) or None,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("restrict tools for agent %s failed: %s", p.id, exc)

        # ② 系统提示角色段（scoped，同名遮蔽 global）
        if p.role_prompt:
            try:
                ctx.try_resolve("system_prompt").section(
                    PromptSection(name=f"role_{p.id}", order=0, text=p.role_prompt),
                    scope=agent,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("add role prompt for agent %s failed: %s", p.id, exc)

        handles[p.id] = handle
    return handles


async def dispose_agents(handles: dict[str, Any]) -> None:
    """拆除所有 handle（异常忽略，尽力清理）。"""
    for h in handles.values():
        try:
            await h.dispose()
        except Exception:  # noqa: BLE001
            logger.debug("dispose agent failed", exc_info=True)
