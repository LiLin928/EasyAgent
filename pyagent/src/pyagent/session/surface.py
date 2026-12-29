"""Surface：日志 → 模型消息的投影。

对应 dsh: packages/core/session/src/surface.ts。

- ``SurfaceManager`` 维护"产生了消息的事件序号"表（surface nodes）
- ``derive_messages()`` 增量推导：纯尾部增长 O(新增)，replace 才整表重建

约定（规格 03-session §4.2）：
1. 纯尾部追加是 **O(新增)**，长会话每步几乎零成本
2. 只有 ``replace``（压缩）才整表重建
3. 返回**新列表但复用 frozen 的 Message**，调用方改不动缓存
"""

from __future__ import annotations

from typing import Any, Callable

from .types import SURFACE_EVENT_TYPES, SessionEvent, SurfaceReplace


class SurfaceManager:
    """维护"参与历史的表面事件序号"与增量推导缓存。"""

    def __init__(self) -> None:
        """初始化表面管理器（节点表、代数、推导缓存）。"""
        self.nodes: list[int] = []            # 参与历史的事件序号，有序
        self.content_generation: int = 0      # 内容代数：replace 或投影变更时递增
        self._derived_nodes: int = 0
        self._derived_generation: int = 0
        self._derived: list[Any] = []

    def accept(self, event: SessionEvent) -> None:
        """吸收一条事件，更新表面节点表。"""
        if event.type not in SURFACE_EVENT_TYPES:
            return
        op = event.surface_op
        if op is None or op == "append":
            self.nodes.append(event.seq)
            return

        # replace：把 [start_seq, end_seq] 移除，换成当前这条
        if isinstance(op, SurfaceReplace):
            start_seq, end_seq = op.start_seq, op.end_seq
        else:
            # 支持 dict 形态（反序列化恢复时可能是 dict）
            start_seq = op["start_seq"]
            end_seq = op["end_seq"]

        # 节点 0 的预留槽（SurfaceReplace(0, 0)）：
        # system/message 作为表面节点 0（「系统提示是历史节点」）。
        #   - 还没有任何节点 → 插到最前（nodes = [seq]）
        #   - 已有节点 0 → 原地替换 nodes[0] = seq（保持节点 0 位置）
        if start_seq == 0 and end_seq == 0:
            if self.nodes:
                self.nodes[0] = event.seq
            else:
                self.nodes.insert(0, event.seq)
            self.content_generation += 1
            return

        try:
            start = self.nodes.index(start_seq)
            end = len(self.nodes) - 1 - self.nodes[::-1].index(end_seq)
        except ValueError:
            self.nodes.append(event.seq)
        else:
            if end >= start:
                self.nodes[start:end + 1] = [event.seq]
            else:
                self.nodes.append(event.seq)
        self.content_generation += 1

    def derive_messages(self, log: list[SessionEvent]) -> list[Any]:
        """从日志推导模型历史（增量）。

        对应 dsh: surface.ts ``deriveMessages()``。
        """
        if self.content_generation != self._derived_generation:
            # 有 replace 或投影变更 → 整表重建
            self._derived = []
            self._derived_nodes = 0
            self._derived_generation = self.content_generation
        derive_fn = derive_event_message
        for seq in self.nodes[self._derived_nodes:]:
            event = log[seq - 1]
            msg = derive_fn(event)
            if msg is not None:       # 空内容（如只带 usage 的 assistant 消息）跳过
                self._derived.append(msg)
        self._derived_nodes = len(self.nodes)
        return list(self._derived)     # 新列表，元素是冻结对象


def derive_event_message(event: SessionEvent) -> Any | None:
    """把一条 surface 事件推导为模型消息；无消息返回 None。

    对应 dsh: ``deriveEventMessage()``（surface.ts:120）。

    - ``user/message``      → 事件 data 本身就是消息（dsh：``return event.data``）
    - ``system/message``    → data.message；空 content → None
    - ``assistant/message`` → data.message；空 content → None（如只带 usage 的 max-tokens）
    - ``tool/result``       → data.message（或由 data 合成）
    """
    data = event.data
    if event.type == "user/message":
        # 兼容两种形态：data 本身就是 UserMessage，或 data.message 是它
        msg = getattr(data, "message", None)
        return msg if msg is not None else data
    if event.type == "system/message":
        msg = getattr(data, "message", None)
        if msg is None or _is_empty_message(msg):
            return None
        return msg
    if event.type == "assistant/message":
        msg = getattr(data, "message", None)
        if msg is None or _is_empty_message(msg):
            return None
        return msg
    if event.type == "tool/result":
        msg = getattr(data, "message", None)
        if msg is not None:
            return msg
        return _tool_result_message(data)
    return None


def _is_empty_message(msg: Any) -> bool:
    """判断消息内容是否为空（例如只有 usage、无 content）。"""
    content = getattr(msg, "content", None)
    if content is None:
        return False          # 没有 content 概念的消息对象（如普通字符串）不算空
    return len(content) == 0


def _tool_result_message(data: Any) -> Any:
    """把 tool/result 事件数据转成消息对象（对齐 dsh 的 ToolResultMessage）。

    M4 的 llm 模块就绪后使用真实的 ``ToolResultMessage``；若不可用则回退到
    一个同结构的本地 dataclass（避免循环依赖）。
    """
    try:
        from pyagent.llm.types import ToolResultMessage  # lazy import
    except Exception:  # pragma: no cover - llm 未就绪时的回退
        ToolResultMessage = None  # type: ignore

    if ToolResultMessage is not None:
        return ToolResultMessage(
            tool_call_id=getattr(data, "call_id", ""),
            content=tuple(getattr(data, "content", ()) or ()),
            is_error=getattr(data, "is_error", None),
        )

    from dataclasses import dataclass, field as dc_field

    @dataclass(frozen=True)
    class _ToolResultMsg:
        role: str = "tool"
        tool_call_id: str = ""
        content: tuple[Any, ...] = dc_field(default_factory=tuple)
        is_error: bool | None = None

    return _ToolResultMsg(
        tool_call_id=getattr(data, "call_id", ""),
        content=tuple(getattr(data, "content", ()) or ()),
        is_error=getattr(data, "is_error", None),
    )
