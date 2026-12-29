"""JSONL 持久化：事件序列化/反序列化 + 路径安全 + 单写者锁。

对应 dsh: packages/session/session-persistence-jsonl。

规格 03-session §7：
- 文件布局：``<root>/<encoded-session-id>/session.v1.jsonl``
- SessionId 必须转义（防 ``../``、``NUL``）
- 惰性创建：``create()`` 不写盘；首个 append 才写
- 每批 flush + fsync；失败则 truncate 回先前长度
- 已提交事件永不重写
- 撕裂尾处理：JSON 解析失败 → 丢弃该行及之后

**刻意简化**（规格 §10）：单一 v1 格式（无代际迁移链）、纯文本 JSONL（无 zstd）、
进程内单写者（不做 flock）。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any

from .errors import SessionCorruptedError, SessionFormatError, SessionLockedError
from .log import Session
from .types import SESSION_FORMAT_VERSION, SessionEvent, SurfaceReplace

# 文件名里的固定部分（对应 dsh 的 session.vN.jsonl）
SESSION_FILE = f"session.v{SESSION_FORMAT_VERSION}.jsonl"
SESSION_LOCK = f".{SESSION_FILE}.lock"


# ---------------------------------------------------------------------------
# 路径安全：编码 session id 为单段安全路径
# ---------------------------------------------------------------------------


def encode_segment(raw: str) -> str:
    """把外部传入的 session id 转义成一个安全的路径段。

    对应 dsh: ``encodeSegment()``。

    - 拒绝空串 / ``.`` / ``..``（否则会写到意外目录或根本不可用）
    - 转义 ``/ \\ : * ? " < > |`` 与所有控制字符（%hh 形式，可逆）
    """
    if not isinstance(raw, str):
        raise ValueError(f"session id must be str, got {type(raw).__name__}")
    if raw in ("", ".", ".."):
        raise ValueError("invalid session id")
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]',
                  lambda m: "%" + format(ord(m.group(0)), "02x"),
                  raw)


def decode_segment(raw: str) -> str:
    """encode_segment 的逆运算（%hh → 原字符）。"""
    return re.sub(r"%([0-9a-fA-F]{2})",
                  lambda m: chr(int(m.group(1), 16)),
                  raw)


# ---------------------------------------------------------------------------
# 序列化：事件 ↔ dict
# ---------------------------------------------------------------------------


def _to_jsonable(value: Any) -> Any:
    """把事件数据递归转成可 JSON 化的值。

    处理 dataclass（按字段转 dict）、SurfaceReplace、递归 list/tuple/dict。
    普通标量原样返回。
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, SurfaceReplace):
        return {"__dataclass__": "SurfaceReplace",
                "op": value.op, "start_seq": value.start_seq, "end_seq": value.end_seq}
    if is_dataclass(value) and not isinstance(value, type):
        name = type(value).__name__
        out: dict[str, Any] = {"__dataclass__": name}
        for f in fields(value):
            out[f.name] = _to_jsonable(getattr(value, f.name))
        return out
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    # 其它对象：用 str 兜底（学习环境下尽量可 JSON 化）
    return str(value)


def event_to_dict(event: SessionEvent) -> dict[str, Any]:
    """把 SessionEvent 转成可 JSON 的 dict。"""
    data: dict[str, Any] = {
        "type": event.type,
        "seq": event.seq,
        "time": event.time,
        "data": _to_jsonable(event.data),
    }
    if event.ignorable is not None:
        data["ignorable"] = event.ignorable
    if event.surface_op is not None:
        data["surface_op"] = _to_jsonable(event.surface_op)
    return data


# 可注册的数据类表（类名 → 类）；测试 / 未来模块（如 llm 的消息类型）用它注册
_DATACLASS_REGISTRY: dict[str, type] = {}


def register_dataclass(cls: type) -> None:
    """把一个 dataclass 注册进反序列化查找表（类名 → 类）。"""
    _DATACLASS_REGISTRY[cls.__name__] = cls


def _resolve_dataclass(name: str) -> type | None:
    """按类名找数据类（用于反序列化）。

    查找顺序：显式注册表 → session.types → llm.types → 已加载的 pyagent.* 模块。
    """
    cls = _DATACLASS_REGISTRY.get(name)
    if cls is not None:
        return cls

    from . import types as st

    cls = getattr(st, name, None)
    if isinstance(cls, type) and is_dataclass(cls):
        return cls
    # 也检查 llm 消息类型（若已定义）
    for mod_name in ("pyagent.llm.types", "pyagent.session.types"):
        try:
            import importlib
            mod = importlib.import_module(mod_name)
            cls = getattr(mod, name, None)
            if isinstance(cls, type) and is_dataclass(cls):
                return cls
        except Exception:
            continue
    return None


def _from_jsonable(value: Any) -> Any:
    """_to_jsonable 的逆：dict 里的 __dataclass__ 还原为数据类实例。"""
    if isinstance(value, list):
        return [_from_jsonable(v) for v in value]
    if isinstance(value, dict):
        if "__dataclass__" in value:
            name = value["__dataclass__"]
            cls = _resolve_dataclass(name)
            kwargs = {k: _from_jsonable(v) for k, v in value.items() if k != "__dataclass__"}
            if cls is not None:
                try:
                    return cls(**kwargs)
                except TypeError:
                    pass
            # 找不到类名（例如来自未来版本）→ 保留 dict 形态
        return {k: _from_jsonable(v) for k, v in value.items()}
    return value


def event_from_dict(raw: dict[str, Any]) -> SessionEvent:
    """把 JSON dict 还原为 SessionEvent。

    校验：``type`` / ``seq`` / ``data`` 必须存在。未知事件类型且无 ignorable
    → ``SessionFormatError``（由 assert_readable 负责）。
    """
    assert_readable(raw)
    surface_op = raw.get("surface_op")
    if isinstance(surface_op, dict) and surface_op.get("__dataclass__") == "SurfaceReplace":
        surface_op = SurfaceReplace(**{k: v for k, v in surface_op.items()
                                       if k != "__dataclass__"})
    return SessionEvent(
        type=raw["type"],
        seq=int(raw["seq"]),
        time=float(raw.get("time", 0.0)),
        data=_from_jsonable(raw.get("data")),
        ignorable=raw.get("ignorable"),
        surface_op=surface_op,
    )


def assert_readable(event: dict[str, Any]) -> None:
    """不认识的类型若无 ``ignorable`` 标记 → 读者必须拒绝重建会话。"""
    from pyagent.kernel.events import event_registry

    if not event_registry.is_known(event.get("type")) and not event.get("ignorable"):
        raise SessionFormatError(
            f'unknown event type "{event.get("type")}" at seq {event.get("seq")}; '
            "it is not marked ignorable, so this session cannot be rebuilt safely"
        )


# ---------------------------------------------------------------------------
# JsonlPersistence
# ---------------------------------------------------------------------------


class JsonlPersistence:
    """一个 session 的 JSONL 持久化。

    对应 dsh: packages/session/session-persistence-jsonl。

    - ``create(root, session_id)``：注册持久化（不写盘 —— 惰性）
    - ``enqueue(event)``：把事件排入写入队列（同步、不阻塞 append）
    - ``flush()``：等待队列写完并 fsync
    - 文件锁：``<session-dir>/.lock`` 存在且被占用 → ``SessionLockedError``
    """

    def __init__(self, root: Path, session_id: str) -> None:
        """初始化 JSONL 持久化（路径、锁文件、写队列）。"""
        self._root = Path(root)
        self._session_id = session_id
        self._dir = self._root / encode_segment(session_id)
        self._file = self._dir / SESSION_FILE
        self._lock_file = self._dir / SESSION_LOCK
        self._queue: list[SessionEvent] = []
        self._handle: Any = None
        self._opened = False
        self._lock_held = False
        # 读取恢复的事实
        self.repaired_events: list[SessionEvent] | None = None
        self.corrupt_tail = False
        self.last_written_seq = 0
        # 撕裂尾被丢弃的字节数（诊断）
        self._torn_tail_bytes = 0

    # ------------------------------------------------------------------ 路径

    @property
    def directory(self) -> Path:
        """会话目录路径。"""
        return self._dir

    @property
    def path(self) -> Path:
        """会话 JSONL 文件路径。"""
        return self._file

    # ------------------------------------------------------------------ 写

    def _ensure_open(self) -> None:
        """首次写入时创建目录、拿锁、打开文件。"""
        if self._opened:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        # 单写者：锁文件已存在（且非本进程）→ SessionLockedError
        if self._lock_file.exists():
            existing = self._lock_file.read_text(encoding="utf-8", errors="replace").strip()
            if existing and existing != str(os.getpid()):
                raise SessionLockedError(
                    f"session {self._session_id!r} is locked by pid {existing}")
        self._lock_file.write_text(str(os.getpid()), encoding="utf-8")
        self._lock_held = True
        # 追加模式打开（文件不存在则创建）
        self._handle = open(self._file, "a", encoding="utf-8")
        self._opened = True

    def enqueue(self, event: SessionEvent) -> None:
        """把事件排入队列（对应 dsh 的持久化异步写入；本实现同步 flush 在 flush() 里）。"""
        self._queue.append(event)

    def flush(self) -> None:
        """把队列里的事件全部写出（每批 flush + fsync；失败回滚该批）。"""
        if not self._queue and not self._opened:
            return
        self._ensure_open()
        h = self._handle
        assert h is not None
        events = self._queue
        self._queue = []
        if not events:
            return
        before = h.tell()
        try:
            for ev in events:
                h.write(json.dumps(event_to_dict(ev), ensure_ascii=False) + "\n")
            h.flush()
            os.fsync(h.fileno())
        except Exception:
            # 回滚：截断回先前长度，不让半个批次残留
            try:
                h.seek(before)
                h.truncate(before)
                h.flush()
            except Exception:
                pass
            raise
        self.last_written_seq = max(self.last_written_seq, events[-1].seq)

    def close(self) -> None:
        """刷盘、关文件、释放锁。"""
        if self._handle is not None:
            self.flush()
            self._handle.close()
            self._handle = None
        if self._lock_held and self._lock_file.exists():
            try:
                self._lock_file.unlink()
            except OSError:
                pass
        self._lock_held = False
        self._opened = False

    # ------------------------------------------------------------------ 读

    def read_events(self) -> list[SessionEvent]:
        """读回全部事件（含撕裂尾处理）。

        - JSON 解析失败的行 → 说明是撕裂的末尾行：丢弃该行及其后所有内容
        - 未知类型且无 ignorable → SessionFormatError
        - 非空但非对象 → SessionCorruptedError
        """
        if not self._file.exists():
            return []
        events: list[SessionEvent] = []
        raw_lines = self._file.read_text(encoding="utf-8", errors="replace").splitlines()
        torn_from: int | None = None
        for i, line in enumerate(raw_lines):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                # 撕裂的末尾行：丢弃该行及其后
                torn_from = i
                self.corrupt_tail = True
                break
            if not isinstance(raw, dict) or "type" not in raw or "seq" not in raw:
                raise SessionCorruptedError(
                    f"line {i + 1} of {self._file}: malformed event record")
            events.append(event_from_dict(raw))
        # 撕裂尾之后的字节：记录但不恢复（对齐 dsh：截断重写只发生在恢复写路径）
        self._torn_tail_bytes = 0
        if torn_from is not None:
            self._torn_tail_bytes = sum(len(l) + 1 for l in raw_lines[torn_from:])
        return events

    # ------------------------------------------------------------------ 恢复

    def repair(self, events: list[SessionEvent]) -> list[SessionEvent]:
        """对读回的事件做崩溃修复（补合成 closer）。

        对应 dsh: packages/core/session/src/repair.ts ``openTurnClosers()``。

        修复规则：
        - 有 ``turn/start`` 但没有对应 ``turn/end`` → 补一条合成 turn/end
          （reason = aborted + interrupted）
        - 有 ``tool/call`` 但没有对应 ``tool/result`` → 补一条合成 tool/result
          （is_error=True, content=[text("tool outcome unknown after interruption")]）
        - 补出的 turn/end 若在 tool/result 之前，顺序保持合法（result 先于 end）
        """
        from .repair import open_turn_closers

        return open_turn_closers(events)
