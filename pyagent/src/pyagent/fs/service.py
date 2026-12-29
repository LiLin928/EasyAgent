"""文件系统服务：LocalFsService + SandboxFsService。

对应 dsh: packages/fs/fs、fs-local、fs-sandbox。

- ``LocalFsService``：本地实现（read/write/edit/list/stat）；写用 O_EXCL / CAS
- ``SandboxFsService``：在写前查 ``ctx.sandbox_policy``（read-only 拒绝、越界拒绝）
"""

from __future__ import annotations

import asyncio
import os
import stat as stat_mod
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from .observation import ObservationPolicy
from .types import (
    Absent,
    CreateIfAbsent,
    FsEditIntent,
    FsEntry,
    FsError,
    FsStat,
    FsTarget,
    FsWriteIntent,
    Present,
    ReadOptions,
    ReadResult,
    ReplaceIfVersion,
    WriteResult,
    version_of,
)


class FsService(ABC):
    """文件系统契约（对应 dsh: packages/fs/fs）。"""

    @abstractmethod
    async def read(self, target: FsTarget,
                   options: ReadOptions | None = None,
                   *, actor: Any = None) -> ReadResult:
        """读取目标文件。``actor`` 是观测状态的所有者（通常 session）。"""
        ...

    @abstractmethod
    async def write(self, target: FsTarget, content: bytes,
                    intent: FsWriteIntent, *, agent: Any = None) -> WriteResult:
        """写入目标文件（带意图：createIfAbsent / replaceIfVersion）。"""
        ...

    @abstractmethod
    async def edit(self, target: FsTarget, intent: FsEditIntent,
                   transform: Callable[[str], str],
                   *, agent: Any = None) -> WriteResult:
        """按意图版本编辑文件（CAS）。"""
        ...

    @abstractmethod
    async def list(self, target: FsTarget) -> list[FsEntry]:
        """列出目录条目。"""
        ...

    @abstractmethod
    async def stat(self, target: FsTarget) -> FsStat:
        """取文件状态。"""
        ...


class LocalFsService(FsService):
    """本地实现（对应 dsh: packages/fs/fs-local）。"""

    def __init__(self, ctx: Any, *, actor: Any = None) -> None:
        """初始化本地 fs 服务（actor 用于记录观测）。"""
        self.ctx = ctx
        self._actor = actor
        self.policy = ObservationPolicy()
        # 注册 fs/* 事件（observation policy 挂载点）
        self._install_events()

    def _install_events(self) -> None:
        """把 fs/* 事件挂到 observation policy（单决策槽）。"""
        ctx = self.ctx
        # fs/write-intent / fs/edit-intent：单决策槽（不调用 next，直接返回决策）
        def _on_write(target: FsTarget, actor: Any):
            """fs/write-intent 监听者：返回写意图（不调 next）。"""
            return self.policy.write_intent(target, actor)

        def _on_read(target: FsTarget, actor: Any):
            """fs/read-intent 监听者：返回读意图。"""
            return self.policy.write_intent(target, actor)

        def _on_edit(target: FsTarget, actor: Any):
            """fs/edit-intent 监听者：返回编辑意图（未读则抛 FS_NOT_OBSERVED）。"""
            return self.policy.edit_intent(target, actor)

        def _on_observed(target: FsTarget, obs: Any, actor: Any):
            """fs/observed 监听者：记录观测状态。"""
            self.policy.observe(target, obs, actor)

        ctx.on("fs/write-intent", _on_write)
        ctx.on("fs/read-intent", _on_read)
        ctx.on("fs/edit-intent", _on_edit)
        ctx.on("fs/observed", _on_observed)

    # ------------------------------------------------------------------ 读

    async def read(self, target: FsTarget,
                   options: ReadOptions | None = None,
                   *, actor: Any = None) -> ReadResult:
        """读取文件；不存在记录 absent 并抛 FS_NOT_FOUND；记录 present 观测。

        ``actor`` 是观测状态的所有者（``write_intent / edit_intent`` 必须用同一
        owner 才查得到这次读）。不传则回退构造时的 ``self._actor``。
        """
        owner = actor if actor is not None else self._actor
        limit = options.max_bytes if options else 1_000_000
        try:
            st = await asyncio.to_thread(os.stat, target.absolute_path)
        except FileNotFoundError:
            # 记录观测：absent
            self.ctx.emit("fs/observed", target, Absent(), owner)
            raise FsError(f'file not found: "{target.display_path}"', "FS_NOT_FOUND") from None
        if stat_mod.S_ISDIR(st.st_mode):
            raise FsError(target.display_path, "FS_IS_DIRECTORY")
        if st.st_size > limit:
            raise FsError(f"file too large: {st.st_size}", "FS_TOO_LARGE")

        content = await asyncio.to_thread(Path(target.absolute_path).read_bytes)
        # 记录观测：present + 版本
        self.ctx.emit("fs/observed", target,
                      Present(version=version_of(target.absolute_path)), owner)
        return ReadResult(content=content, encoding="utf8")

    # ------------------------------------------------------------------ 写

    async def write(self, target: FsTarget, content: bytes,
                    intent: FsWriteIntent, *, agent: Any = None) -> WriteResult:
        """按意图写入：createIfAbsent 用 O_EXCL，replaceIfVersion 用版本 CAS。"""
        if intent.kind == "createIfAbsent":
            return await self._write_create_only(target, content)
        # replaceIfVersion：CAS
        current = version_of(target.absolute_path)
        if current != intent.version:
            raise FsError(f"version conflict on {target.display_path}",
                          "FS_VERSION_CONFLICT")
        await asyncio.to_thread(Path(target.absolute_path).write_bytes, content)
        return WriteResult(written=len(content))

    async def _write_create_only(self, target: FsTarget,
                                 content: bytes) -> WriteResult:
        # O_EXCL：并发时只有一个成功，其余 EEXIST（原子性）
        """只创建不覆盖（O_EXCL，原子）。"""
        def _create() -> int:
            """在后台线程里用 os.open(O_EXCL) 创建并写入。"""
            fd = os.open(target.absolute_path,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                os.write(fd, content)
            finally:
                os.close(fd)
            return len(content)

        try:
            n = await asyncio.to_thread(_create)
        except FileExistsError:
            raise FsError(f"file already exists: {target.display_path}",
                          "FS_ALREADY_EXISTS") from None
        return WriteResult(written=n)

    # ------------------------------------------------------------------ 编辑

    async def edit(self, target: FsTarget, intent: FsEditIntent,
                   transform: Callable[[str], str],
                   *, agent: Any = None) -> WriteResult:
        # 先校验当前版本（CAS）
        """按版本 CAS 编辑文件：读旧文本 → transform → 写回。"""
        try:
            current = version_of(target.absolute_path)
        except FileNotFoundError:
            raise FsError(f'cannot edit "{target.display_path}": not found',
                          "FS_NOT_FOUND") from None
        if current != intent.version:
            raise FsError(f"version conflict on {target.display_path}",
                          "FS_VERSION_CONFLICT")
        old_text = await asyncio.to_thread(
            Path(target.absolute_path).read_text, encoding="utf-8", errors="replace")
        new_text = transform(old_text)
        await asyncio.to_thread(Path(target.absolute_path).write_text, new_text,
                                encoding="utf-8")
        return WriteResult(written=len(new_text))

    # ------------------------------------------------------------------ list / stat

    async def list(self, target: FsTarget) -> list[FsEntry]:
        """列出目录下的条目（按名字排序）。"""
        p = Path(target.absolute_path)
        entries = await asyncio.to_thread(lambda: sorted(p.iterdir()))
        out = []
        for child in entries:
            st = child.stat()
            out.append(FsEntry(name=child.name, is_dir=child.is_dir(), size=st.st_size))
        return out

    async def stat(self, target: FsTarget) -> FsStat:
        """取文件状态（不存在抛 FS_NOT_FOUND）。"""
        try:
            st = await asyncio.to_thread(os.stat, target.absolute_path)
        except FileNotFoundError:
            raise FsError(f'not found: "{target.display_path}"', "FS_NOT_FOUND") from None
        return FsStat(size=st.st_size, is_dir=stat_mod.S_ISDIR(st.st_mode),
                      mtime_ns=st.st_mtime_ns)


class SandboxFsService(LocalFsService):
    """沙箱文件系统：写前先查 ``ctx.sandbox_policy``（第二道闸）。

    - read-only → 拒绝写（错误信息含沙箱标记）
    - write 目标不在 writable_roots → 拒绝
    """

    def __init__(self, ctx: Any, *, agent: Any = None, actor: Any = None) -> None:
        """初始化沙箱 fs 服务（绑定 agent 以解析策略）。"""
        super().__init__(ctx, actor=actor)
        self._agent = agent

    def _policy(self, agent: Any = None) -> Any:
        """解析当前沙箱策略（无 sandbox_policy 服务则 None）。

        ``agent`` 优先于构造时绑定的 ``self._agent``；cwd 取 ``agent.meta["cwd"]``。
        """
        sp = self.ctx.try_resolve("sandbox_policy")
        if sp is None:
            return None
        a = agent if agent is not None else self._agent
        md = getattr(a, "meta", None) or {}
        cwd = md.get("cwd") if isinstance(md, dict) else None
        try:
            return sp.resolve(a, cwd=cwd)
        except Exception:
            return None

    def _check_write(self, target: FsTarget, agent: Any = None) -> None:
        """写前检查：read-only 拒绝、workspace 外拒绝。

        有 agent 时 workspace-write 的 ``writable_roots`` 为空 → 用 agent cwd
        （或进程 cwd）兜底；无 agent 时保持旧行为（roots 为空 → 不检查）。
        """
        import os as _os
        policy = self._policy(agent)
        if policy is None:
            return
        if policy.mode == "read-only":
            raise FsError(
                "[sandbox: file access denied under read-only mode]",
                "FS_SANDBOX_DENIED",
            )
        if policy.mode == "workspace-write":
            roots = policy.writable_roots
            if not roots and agent is not None:
                md = getattr(agent, "meta", None) or {}
                cwd = md.get("cwd") if isinstance(md, dict) else None
                roots = (cwd or _os.getcwd(),)
            if roots:
                from pyagent.sandbox.types import is_within_roots
                if not is_within_roots(target.absolute_path, roots):
                    raise FsError(
                        f"[sandbox: file access denied under workspace-write mode] "
                        f"path outside workspace: {target.display_path}",
                        "FS_SANDBOX_DENIED",
                    )

    async def write(self, target: FsTarget, content: bytes,
                    intent: FsWriteIntent, *, agent: Any = None) -> WriteResult:
        """先做沙箱写检查，再写。"""
        self._check_write(target, agent)
        return await super().write(target, content, intent)

    async def edit(self, target: FsTarget, intent: FsEditIntent,
                   transform: Callable[[str], str],
                   *, agent: Any = None) -> WriteResult:
        """先做沙箱写检查，再编辑。"""
        self._check_write(target, agent)
        return await super().edit(target, intent, transform)
