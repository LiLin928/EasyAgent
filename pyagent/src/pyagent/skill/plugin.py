"""M10 skill 插件：注册 ``ctx.skills`` + 两个工具 + ``agent/pre-step`` 目录注入。

对应 dsh: packages/skill/tool-skill 的插件入口（简化）。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from pyagent.agent.types import EnterDecision
from pyagent.llm import TextBlock, UserMessage

from .filesystem import FilesystemSkillProvider
from .registry import SkillsService
from .render import render_catalog_message
from .tool import create_skill_tool, skill_tool

logger = logging.getLogger(__name__)

# 目录消息的标记（用于在历史里找回并替换：content 里含 <available_skills> 且 source=injected）
CATALOG_MARKER = "<available_skills>"


def _catalog_text_of(message: Any) -> str | None:
    """如果这是一条「技能目录」消息，返回其文本；否则 None。"""
    if getattr(message, "source", None) != "injected":
        return None
    content = getattr(message, "content", ()) or ()
    texts = [getattr(b, "text", "") for b in content
             if getattr(b, "type", None) == "text"]
    text = "\n".join(texts)
    if CATALOG_MARKER in text and "<system-reminder>" in text:
        return text
    return None


def _make_catalog_message(text: str) -> UserMessage:
    """构造一条注入的目录消息。"""
    return UserMessage(content=(TextBlock(text=text),), source="injected")


def _session_catalog_text(session: Any) -> str | None:
    """在 session 历史里找最近一条技能目录消息的文本。"""
    log = getattr(session, "log", None) or []
    for ev in reversed(log):
        data = getattr(ev, "data", None)
        msg = getattr(data, "message", None)
        if msg is None:
            continue
        text = _catalog_text_of(msg)
        if text is not None:
            return text
    return None


class SkillPlugin:
    """skill 插件。"""

    name = "skill"
    inject = ("tools",)

    def apply(self, ctx: Any, config: Any) -> None:
        """注册 SkillsService + 两个工具 + pre-step 目录注入。"""
        svc = SkillsService(ctx)
        ctx.provide("skills", svc)
        svc.register_provider("filesystem", FilesystemSkillProvider())

        tools = ctx.try_resolve("tools")
        if tools is not None:
            tools.register(skill_tool)
            tools.register(create_skill_tool)

        async def on_pre_step(payload: dict[str, Any], nxt: Any) -> Any:
            """agent/pre-step：把 <available_skills> 目录注入/替换进本轮输入。"""
            decision = await nxt()
            if getattr(decision, "kind", None) != "enter":
                return decision
            agent = payload.get("agent")
            session = getattr(agent, "session", None) if agent is not None else None
            # cwd 优先级：agent.meta["cwd"] → session.cwd → 进程 cwd
            meta = getattr(agent, "meta", None) if agent is not None else None
            cwd = meta.get("cwd") if isinstance(meta, dict) else None
            if not cwd:
                cwd = getattr(session, "cwd", None) if session is not None else None
            if not cwd:
                cwd = os.getcwd()
            try:
                snap = await svc.snapshot(cwd=cwd, scope=agent)
            except Exception as exc:  # noqa: BLE001
                logger.warning("skill catalog snapshot failed: %s", exc)
                return decision
            if not snap.complete:
                return decision
            skills = [s for s in snap.skills if s.invocation.model_invocable]
            new_text = render_catalog_message(skills) if skills else None

            messages: list[Any] = list(decision.messages)
            session_text = _session_catalog_text(session) if session is not None else None

            # 会话里已有目录消息 → 与本次比较
            if session_text is not None:
                if session_text == new_text:
                    return decision
                # 不同：把 decision.messages 里旧的目录消息换掉；没有就加一条
                replaced = False
                for i, m in enumerate(messages):
                    if _catalog_text_of(m) is not None:
                        if new_text is not None:
                            messages[i] = _make_catalog_message(new_text)
                        else:
                            messages.pop(i)
                        replaced = True
                        break
                if not replaced and new_text is not None:
                    messages.append(_make_catalog_message(new_text))
                return EnterDecision(messages=tuple(messages))

            # 会话里从未注入过
            if new_text is None:
                return decision
            messages.append(_make_catalog_message(new_text))
            return EnterDecision(messages=tuple(messages))

        ctx.on("agent/pre-step", on_pre_step)


default = SkillPlugin()
