"""项目注册表（多项目 + 每个项目各自一组 A/B 智能体）。

- 项目 id 自增：p1、p2……（持久化到 ``<sessions_root>/projects.json``）；
- 懒加载：``handle(project, profile)`` 首次访问时才建 agent（不预先建）；
- 恢复：agent 懒创建时，若磁盘已有该 session 的 JSONL 则用 ``sessions.open`` 恢复；
- 隔离：每个项目的 agent ``meta["cwd"]`` 落在项目根下，写边界天然限定在本项目。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent_profiles import AgentProfile, build_agent, profile_by_id

logger = logging.getLogger(__name__)

#: 默认项目 id 前缀（p1、p2、…）。
ID_PREFIX = "p"


@dataclass(frozen=True)
class Project:
    """一个项目：id（自增）+ 根目录 + 显示名。"""

    id: str
    root: str
    name: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "root": self.root, "name": self.name}


def _atomic_write(path: Path, data: Any) -> None:
    """写文件（临时文件 + 替换，尽量原子）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.replace(tmp, path)
    except OSError:
        # 失败则退回直接写
        path.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass


class ProjectService:
    """项目注册表 + 懒加载的 agent 句柄缓存。"""

    def __init__(self, ctx: Any, *, store_path: str | os.PathLike[str],
                 profiles: tuple[AgentProfile, ...] | None = None) -> None:
        """初始化：读 ``projects.json``（若存在）。"""
        self.ctx = ctx
        self.store_path = Path(store_path)
        self.profiles = profiles
        self._projects: dict[str, Project] = {}
        self._next_id: int = 1
        # project_id → profile_id → AgentHandle（懒加载缓存）
        self._handles: dict[str, dict[str, Any]] = {}
        self._load()

    # ------------------------------------------------------------------ 持久化

    def _load(self) -> None:
        if not self.store_path.exists():
            return
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("projects.json unreadable: %s", exc)
            return
        self._next_id = int(data.get("next_id") or 1)
        for raw in data.get("projects") or []:
            pid = str(raw.get("id") or "")
            root = str(raw.get("root") or "")
            if not pid or not root:
                continue
            self._projects[pid] = Project(id=pid, root=root, name=str(raw.get("name") or pid))

    def _save(self) -> None:
        data = {
            "next_id": self._next_id,
            "projects": [p.to_dict() for p in self._projects.values()],
        }
        _atomic_write(self.store_path, data)

    # ------------------------------------------------------------------ 读

    def list(self) -> list[Project]:
        """列出所有项目（按 id 数值排序）。"""
        return sorted(self._projects.values(), key=lambda p: _id_num(p.id))

    def get(self, project_id: str) -> Project | None:
        """按 id 取项目（不存在 None）。"""
        return self._projects.get(project_id)

    def find_by_root(self, root: str | os.PathLike[str]) -> Project | None:
        """按根目录找项目（规范化后比较）。"""
        target = _norm_root(root)
        for p in self._projects.values():
            if _norm_root(p.root) == target:
                return p
        return None

    # ------------------------------------------------------------------ 写

    def create(self, root: str | os.PathLike[str], name: str = "") -> Project:
        """新建项目：分配自增 id（p1/p2…）、建根目录、落盘（**不再建 A/B 子目录**）。

        输入什么路径就是什么路径：A/B 的工作区都直接用这个 root。
        同路径已有项目 → 返回已有项目（不重复创建）。
        目录创建失败会抛 ``ProjectDirError``（带路径与原因，API 层映射成 4xx）。
        """
        from .agent_profiles import ProjectDirError, ensure_dir

        existing = self.find_by_root(root)
        if existing is not None:
            return existing
        root_path = Path(root).expanduser()
        root_path = root_path.resolve()
        # 只建根目录本身；不再预建 A/B 子目录（用户输入什么路径就是什么路径）
        ensure_dir(root_path)
        if not os.access(root_path, os.W_OK):
            raise ProjectDirError(root_path, "目录不可写（os.access W_OK 为假）")
        pid = f"{ID_PREFIX}{self._next_id}"
        self._next_id += 1
        project = Project(id=pid, root=str(root_path), name=name or pid)
        self._projects[pid] = project
        self._save()
        return project

    def remove(self, project_id: str) -> bool:
        """删除项目记录（不删磁盘文件；先释放已缓存的 agent）。"""
        if project_id not in self._projects:
            return False
        self.close(project_id)
        self._projects.pop(project_id, None)
        self._save()
        return True

    # ------------------------------------------------------------------ 懒加载

    def open(self, project_id: str, profile_id: str = "A") -> Any:
        """取项目下某档案的 agent（懒加载：首次访问才建；已缓存则复用）。

        若磁盘已有该 session 的 JSONL，会由 agent 工厂的 ``_ensure_session``
        恢复（``sessions.open``）。
        """
        project = self._projects.get(project_id)
        if project is None:
            raise KeyError(f"unknown project {project_id!r}")
        per_project = self._handles.setdefault(project_id, {})
        handle = per_project.get(profile_id)
        if handle is not None:
            return handle
        profile = None
        if self.profiles is not None:
            profile = next((p for p in self.profiles if p.id == profile_id), None)
        if profile is None:
            profile = profile_by_id(profile_id)
        if profile is None:
            raise KeyError(f"unknown agent profile {profile_id!r}")
        # 懒加载建 agent；目录创建失败（PermissionError 等）包装成 ProjectDirError，
        # 且不写入缓存（下次请求可重试）。
        from .agent_profiles import ProjectDirError

        try:
            handle = build_agent(
                self.ctx,
                project_root=Path(project.root),
                profile=profile,
                project_id=project_id,
            )
        except ProjectDirError:
            raise
        except PermissionError as exc:
            raise ProjectDirError(
                Path(project.root),
                f"权限不足（{exc}）。请确认该目录可写，或换一个可写路径",
            ) from exc
        except OSError as exc:
            raise ProjectDirError(
                Path(project.root),
                f"{exc}",
            ) from exc
        per_project[profile_id] = handle
        return handle

    def handle(self, project_id: str, profile_id: str = "A") -> Any:
        """同 ``open``（语义化别名）。"""
        return self.open(project_id, profile_id)

    def agent(self, project_id: str, profile_id: str = "A") -> Any:
        """取 agent 对象（懒加载的句柄的 .agent）。"""
        return self.open(project_id, profile_id).agent

    def loaded_agents(self, project_id: str) -> list[str]:
        """该项目已创建的 agent id 列表（不触发懒加载）。"""
        return list(self._handles.get(project_id, {}).keys())

    def close(self, project_id: str) -> None:
        """释放某项目已缓存的 agent（dispose 是异步的；这里只做同步解引用 + 尽力取消）。"""
        per_project = self._handles.pop(project_id, None)
        if not per_project:
            return
        for handle in per_project.values():
            agent = getattr(handle, "agent", None)
            if agent is None:
                continue
            try:
                agent.cancel({"kind": "disposed"})
            except Exception:  # noqa: BLE001
                pass

    async def close_async(self, project_id: str) -> None:
        """异步释放：逐个 await dispose。"""
        per_project = self._handles.pop(project_id, None)
        if not per_project:
            return
        for handle in per_project.values():
            try:
                await handle.dispose()
            except Exception:  # noqa: BLE001
                logger.debug("dispose project agent failed", exc_info=True)

    async def dispose_all(self) -> None:
        for pid in list(self._handles):
            await self.close_async(pid)


def _id_num(pid: str) -> int:
    """从 p12 取 12（排序用；不合法返回大值）。"""
    try:
        return int(pid.lstrip("p"))
    except Exception:  # noqa: BLE001
        return 10 ** 9


def _norm_root(root: str | os.PathLike[str]) -> str:
    """根目录规范化（比较用）。"""
    try:
        return str(Path(root).expanduser().resolve()).lower()
    except Exception:  # noqa: BLE001
        return str(root)


__all__ = ["Project", "ProjectService", "ID_PREFIX"]


# ---------------------------------------------------------------------------
# 插件入口（可选：base.yml 的 projects 条目）
# ---------------------------------------------------------------------------


class ProjectsPlugin:
    """把 ``ProjectService`` 挂到 ``ctx.projects``（store 放 sessions root 下）。"""

    name = "projects"
    inject = ()

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 ProjectService：``<sessions_root>/projects.json``。"""
        cfg = config if isinstance(config, dict) else {}
        sessions = ctx.try_resolve("sessions")
        root = getattr(sessions, "root", None) if sessions is not None else None
        store_dir = Path(root) if root is not None else Path(cfg.get("store_dir", "./sessions"))
        store_path = store_dir / "projects.json"
        svc = ProjectService(ctx, store_path=store_path)
        ctx.provide("projects", svc)


default = ProjectsPlugin()
