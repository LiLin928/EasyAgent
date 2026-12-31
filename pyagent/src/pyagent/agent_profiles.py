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

from pyagent.agent.types import AgentHandle

logger = logging.getLogger(__name__)


class ProjectDirError(RuntimeError):
    """项目/agent 目录创建失败（路径 + 原因，便于 API 层返回可读错误）。"""

    def __init__(self, path: str | Path, reason: str) -> None:
        self.path = str(path)
        self.reason = reason
        super().__init__(f"无法使用目录 {self.path}：{reason}")


def ensure_dir(path: Path) -> None:
    """确保目录存在；失败抛 ProjectDirError（带路径 + 原因，不裸抛 PermissionError）。

    - 父目录不存在 → 递归创建（parents=True）；
    - 已存在但不是目录 → 报错；
    - 权限不足/被占用 → 给出可操作提示。
    """
    p = Path(path)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        pass
    except PermissionError as exc:
        raise ProjectDirError(
            p,
            f"权限不足（{exc}）。请确认父目录可写、未被杀毒软件/其它进程占用，"
            "或换一个可写路径（如 D:\\proj\\<name>）",
        ) from exc
    except OSError as exc:
        raise ProjectDirError(p, f"{exc}") from exc
    if not p.is_dir():
        raise ProjectDirError(p, "路径已存在但不是目录（无法作为工作区）")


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
    provider: str = "deepseek"                 # LLM provider（测试可用 mock）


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


def build_agent(ctx: Any, *, project_root: Path, profile: AgentProfile,
                project_id: str = "", session_id: str | None = None) -> Any:
    """建单个 agent（多项目 / 懒加载用）。

    - ``session_id`` 默认 ``f"{project_id}/{profile.id}"``（``project_id`` 空时用
      ``profile.id``，兼容旧的全局 A/B）；
    - cwd = ``project_root``（**项目里输入什么路径就是什么路径**，不再拼
      ``<profile.cwd>`` 子目录）；自动创建该目录本身；
    - 工具可见性：``agent.ctx.tools.restrict(allow=..., deny=...)``（scoped）；
    - 系统提示角色段：``system_prompt.section(..., scope=agent)``（scoped）。
    """
    from pyagent.agent.types import AgentOptions, CreateAgentOptions
    from pyagent.prompt.types import PromptSection

    sid = session_id or (f"{project_id}/{profile.id}" if project_id else profile.id)
    cwd = Path(project_root).resolve()
    ensure_dir(cwd)

    meta: dict[str, Any] = {"cwd": str(cwd), "role": profile.id}
    if project_id:
        meta["project"] = project_id
    handle = ctx.agents.create(CreateAgentOptions(
        session_id=sid,
        meta=meta,
        options=AgentOptions(
            provider=profile.provider,
            model=profile.model,
            max_parallel_tool_calls=profile.max_parallel_tool_calls,
        ),
    ))
    agent = handle.agent

    # ① 工具可见性（scoped restriction，只影响这个 agent）
    if profile.allow or profile.deny:
        try:
            agent.ctx.tools.restrict(
                allow=list(profile.allow) or None,
                deny=list(profile.deny) or None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("restrict tools for agent %s failed: %s", sid, exc)

    # ② 系统提示角色段（scoped，同名遮蔽 global）
    if profile.role_prompt:
        try:
            ctx.try_resolve("system_prompt").section(
                PromptSection(name=f"role_{profile.id}", order=0, text=profile.role_prompt),
                scope=agent,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("add role prompt for agent %s failed: %s", sid, exc)

    return handle


def build_project(ctx: Any, project_root: Path, project_id: str,
                  profiles: tuple[AgentProfile, ...] | None = None) -> dict[str, AgentHandle]:
    """建一个项目的全部档案 agent，返回 ``{profile.id: AgentHandle}``。"""
    root = Path(project_root)
    out: dict[str, AgentHandle] = {}
    for p in (profiles if profiles is not None else PROFILES):
        out[p.id] = build_agent(ctx, project_root=root, profile=p, project_id=project_id)
    return out


def build_agents(ctx: Any, *, workspace: Path,
                 profiles: tuple[AgentProfile, ...] | None = None) -> dict[str, Any]:
    """按档案列表创建 agent（兼容旧的单 workspace 行为）。

    返回 ``{profile.id: AgentHandle}``，session_id 仍用 ``profile.id``（A/B）。
    旧的单 workspace 行为保留 ``<workspace>/<profile.cwd>``（A 在 ``workspace/A``、B 在
    ``workspace/B``）；多项目的 ``build_agent`` 则直接用 ``project_root``。
    """
    ws = Path(workspace)
    out: dict[str, AgentHandle] = {}
    for p in (profiles if profiles is not None else PROFILES):
        out[p.id] = build_agent(ctx, project_root=ws / p.cwd, profile=p, project_id="")
    return out


async def dispose_agents(handles: dict[str, Any]) -> None:
    """拆除所有 handle（异常忽略，尽力清理）。"""
    for h in handles.values():
        try:
            await h.dispose()
        except Exception:  # noqa: BLE001
            logger.debug("dispose agent failed", exc_info=True)
