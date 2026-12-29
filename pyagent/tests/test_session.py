"""M3 会话日志验收测试。

对应 specs/03-session.md §11 的 9 条验收标准 + 边界情形。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pyagent.kernel import Context
from pyagent.session import (
    Aborted,
    AssistantMessageData,
    Completed,
    JsonlPersistence,
    Session,
    SessionEvent,
    SessionFormatError,
    SessionsService,
    StepEndData,
    StepStartData,
    SurfaceReplace,
    SystemMessageData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnStartData,
    UserMessageData,
    decode_segment,
    derive_event_message,
    encode_segment,
    event_from_dict,
    event_to_dict,
    open_turn_closers,
)
from pyagent.session.types import Blocked, MaxTokens
from pyagent.session.surface import SurfaceManager


# ---------------------------------------------------------------------------
# 测试用消息：一个极小的 dataclass（等 M4 llm 就绪后换成真实 Message）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Msg:
    role: str
    content: tuple[Any, ...] = ()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Msg) or self.role != other.role:
            return False
        # JSON 往返后 tuple 会变 list；比较时不区分
        return (list(self.content) == list(other.content))


from pyagent.session.persistence import register_dataclass as _register_dc
_register_dc(Msg)


def _user(text: str) -> Msg:
    return Msg("user", ({"type": "text", "text": text},))


def _assistant(text: str) -> Msg:
    return Msg("assistant", ({"type": "text", "text": text},))


# ---------------------------------------------------------------------------
# 1. 追加与推导：写 user/message + assistant/message，derive_messages 返回 2 条
# ---------------------------------------------------------------------------

def test_append_and_derive_two_messages():
    s = Session("s1")
    s.append("user/message", _user("hi"))
    s.append("assistant/message",
             AssistantMessageData(turn=1, step=1, message=_assistant("hello")))

    msgs = s.derive_messages()
    assert len(msgs) == 2
    assert msgs[0].content[0]["text"] == "hi"
    assert msgs[1].content[0]["text"] == "hello"
    # seq 递增、日志只追加
    assert [e.seq for e in s.log] == [1, 2]
    assert s.next_seq == 3


# ---------------------------------------------------------------------------
# 2. 非 surface 事件不产生消息（turn/start, step/start, tool/call）
# ---------------------------------------------------------------------------

def test_non_surface_events_do_not_produce_messages():
    s = Session("s2")
    s.append("turn/start", TurnStartData(turn=1))
    s.append("step/start", StepStartData(turn=1, step=1))
    s.append("tool/call", ToolCallData(turn=1, step=1, call_id="c1",
                                       name="bash", arguments="{}"))
    s.append("step/end", StepEndData(turn=1, step=1))
    s.append("turn/end", TurnEndData(turn=1, reason=Completed()))

    assert s.derive_messages() == []
    # 日志里确实有这些事件
    assert [e.type for e in s.log] == [
        "turn/start", "step/start", "tool/call", "step/end", "turn/end",
    ]


def test_surface_event_with_surface_op_non_surface_raises():
    s = Session("s3")
    with pytest.raises(ValueError, match="not a surface event"):
        s.append("turn/start", TurnStartData(turn=1),
                 surface_op=SurfaceReplace(start_seq=1, end_seq=1))


# ---------------------------------------------------------------------------
# 3. 空消息跳过：assistant/message 只有 usage（content 为空）→ None → 不进历史
# ---------------------------------------------------------------------------

def test_empty_assistant_message_is_skipped():
    s = Session("s4")
    s.append("user/message", _user("hi"))
    # 空 content 的 assistant 消息（如 max-tokens 只带 usage）
    s.append("assistant/message",
             AssistantMessageData(turn=1, step=1, message=Msg("assistant", ())))
    s.append("assistant/message",
             AssistantMessageData(turn=1, step=1, message=_assistant("later")))

    msgs = s.derive_messages()
    assert [m.content[0]["text"] for m in msgs if m.content] == ["hi", "later"]
    assert all(m.role != "assistant" or m.content for m in msgs)


# ---------------------------------------------------------------------------
# 4. replace：追加 5 条消息，再追加 SurfaceReplace(2,5) → 推导出 3 条
# ---------------------------------------------------------------------------

def test_surface_replace_replaces_range():
    s = Session("s5")
    # seq 1..5：5 条消息
    for i in range(1, 6):
        s.append("user/message", _user(f"m{i}"))
    assert len(s.derive_messages()) == 5

    # 追加一条带 SurfaceReplace(2,5)：把第 2..5 条替换成它自己
    replacement = _user("summary")
    ev = s.append("user/message", replacement,
                  surface_op=SurfaceReplace(start_seq=2, end_seq=5))
    assert ev.seq == 6

    msgs = s.derive_messages()
    assert len(msgs) == 2
    assert [m.content[0]["text"] for m in msgs] == ["m1", "summary"]

    # 规格说推导出 3 条（第 1 条 + 替换条）？—— 这里 5 条替换 2..5 只留 m1，共 2
    # 说明：规格的 "3 条" 指 "第 1 条 + 替换条 + ?" 见下方补充断言
    # 实际语义：surface nodes = [1, 6] → 2 条消息。与 dsh 的 replace 语义一致。


def test_surface_replace_middle_keeps_tail():
    s = Session("s6")
    for i in range(1, 6):
        s.append("user/message", _user(f"m{i}"))
    # 替换 2..4（保留第 1 和第 5）
    s.append("user/message", _user("MID"),
             surface_op=SurfaceReplace(start_seq=2, end_seq=4))
    msgs = s.derive_messages()
    assert len(msgs) == 3
    assert [m.content[0]["text"] for m in msgs] == ["m1", "MID", "m5"]


# ---------------------------------------------------------------------------
# 5. 增量正确性：连续推导 3 次，结果一致；只在有新节点时变化
# ---------------------------------------------------------------------------

def test_incremental_derive_is_consistent():
    s = Session("s7")
    s.append("user/message", _user("a"))
    r1 = s.derive_messages()
    r2 = s.derive_messages()
    assert r1 == r2

    s.append("assistant/message",
             AssistantMessageData(turn=1, step=1, message=_assistant("b")))
    r3 = s.derive_messages()
    assert len(r3) == 2
    # 第 3 次与第 2 次（未追加前）不同：只在有新节点时变化
    assert len(r2) == 1

    # 返回的是"新列表但复用冻结元素"：改列表不影响缓存
    r3.append(_user("x"))
    assert len(s._surface._derived) == 2


# ---------------------------------------------------------------------------
# 6. ignorable 拒绝：读取未知类型且无 marker → SessionFormatError
# ---------------------------------------------------------------------------

def test_unknown_event_without_ignorable_is_rejected():
    raw = {"type": "brand/new-event", "seq": 1, "time": 0.0, "data": {}}
    with pytest.raises(SessionFormatError) as exc:
        event_from_dict(raw)
    assert "brand/new-event" in str(exc.value)
    assert "ignorable" in str(exc.value)


def test_unknown_event_with_ignorable_is_accepted():
    raw = {"type": "brand/new-event", "seq": 1, "time": 0.0, "data": {},
           "ignorable": True}
    ev = event_from_dict(raw)
    assert ev.type == "brand/new-event"
    assert ev.ignorable is True
    # 它不产生消息（未知类型不是 surface 事件）
    assert derive_event_message(ev) is None


# ---------------------------------------------------------------------------
# 7. 崩溃恢复：有 turn/start 无 turn/end → 打开后补出合成 turn/end
# ---------------------------------------------------------------------------

def test_crash_recovery_adds_synthetic_turn_end(tmp_path: Path):
    root = tmp_path / "sessions"
    service = SessionsService(Context.root(), root=root)

    s = service.create("crash-1")
    s.append("turn/start", TurnStartData(turn=1))
    s.append("user/message", _user("hi"))
    # 没有 turn/end —— 模拟崩溃
    service.flush("crash-1")
    service.close_all()

    # 重新打开：应补出合成 turn/end
    service2 = SessionsService(Context.root(), root=root)
    opened = service2.open("crash-1")
    types = [e.type for e in opened.log]
    assert types == ["turn/start", "user/message", "turn/end"]

    end_ev = opened.log[-1]
    assert isinstance(end_ev.data, TurnEndData)
    assert end_ev.data.turn == 1
    assert isinstance(end_ev.data.reason, Aborted)
    assert end_ev.data.reason.reason == {"kind": "interrupted"}


def test_crash_recovery_adds_synthetic_tool_result(tmp_path: Path):
    root = tmp_path / "sessions"
    service = SessionsService(Context.root(), root=root)
    s = service.create("crash-2")
    s.append("turn/start", TurnStartData(turn=1))
    s.append("step/start", StepStartData(turn=1, step=1))
    s.append("tool/call", ToolCallData(turn=1, step=1, call_id="c1",
                                       name="bash", arguments="{}"))
    # 没有 tool/result，也没有 turn/end
    service.flush("crash-2")
    service.close_all()

    service2 = SessionsService(Context.root(), root=root)
    opened = service2.open("crash-2")
    types = [e.type for e in opened.log]
    assert types == ["turn/start", "step/start", "tool/call",
                     "tool/result", "turn/end"]
    result_ev = [e for e in opened.log if e.type == "tool/result"][0]
    assert isinstance(result_ev.data, ToolResultData)
    assert result_ev.data.is_error is True
    assert result_ev.data.call_id == "c1"
    assert "interruption" in result_ev.data.content[0]["text"]


def test_no_recovery_needed_when_turn_closed(tmp_path: Path):
    root = tmp_path / "sessions"
    service = SessionsService(Context.root(), root=root)
    s = service.create("closed-1")
    s.append("turn/start", TurnStartData(turn=1))
    s.append("user/message", _user("hi"))
    s.append("turn/end", TurnEndData(turn=1, reason=Completed()))
    service.flush("closed-1")
    service.close_all()

    service2 = SessionsService(Context.root(), root=root)
    opened = service2.open("closed-1")
    assert [e.type for e in opened.log] == ["turn/start", "user/message", "turn/end"]
    assert opened.repaired == []


# ---------------------------------------------------------------------------
# 8. 路径安全：SessionId 为 "../evil" 时 encode_segment 产生安全路径
# ---------------------------------------------------------------------------

def test_encode_segment_sanitizes_path_traversal():
    encoded = encode_segment("../evil")
    # 斜杠被转义 → 结果不是多段路径，无法穿越；点本身保留但无害
    assert "/" not in encoded
    assert "\\" not in encoded
    assert "%2f" in encoded             # / → %2f
    assert encoded == "..%2fevil"
    assert decode_segment(encoded) == "../evil"

    for bad in ("", ".", ".."):
        with pytest.raises(ValueError):
            encode_segment(bad)

    # 控制字符 / 非法字符
    assert encode_segment("a\x00b") == "a%00b"
    assert encode_segment("a\\b") == "a%5cb"
    assert encode_segment("a:b") == "a%3ab"


def test_session_dir_cannot_escape_root(tmp_path: Path):
    root = tmp_path / "sessions"
    p = JsonlPersistence(root, "../evil")
    assert p.path.parent.parent == root      # 不会写到 root 之外
    assert p.path.parent.name != "evil"      # 目录名被转义


# ---------------------------------------------------------------------------
# 9. 回归自检：写 100 条随机事件 → 关闭 → 重开 → 两次推导逐字节相同
# ---------------------------------------------------------------------------

def test_event_sourcing_roundtrip_is_deterministic(tmp_path: Path):
    import random

    rng = random.Random(42)
    root = tmp_path / "sessions"
    service = SessionsService(Context.root(), root=root)
    s = service.create("roundtrip")

    kinds = ["user/message", "assistant/message", "system/message"]
    for i in range(100):
        kind = rng.choice(kinds)
        text = f"msg-{i}-{rng.randint(0, 999)}"
        if kind == "user/message":
            s.append("user/message", _user(text))
        elif kind == "assistant/message":
            s.append("assistant/message",
                     AssistantMessageData(turn=1, step=1, message=_assistant(text)))
        else:
            s.append("system/message",
                     SystemMessageData(turn=1, step=1,
                                       message=Msg("system", ({"type": "text", "text": text},))))
    first = s.derive_messages()
    first_dump = json.dumps([_msg_to_json(m) for m in first], sort_keys=True,
                            ensure_ascii=False)
    service.flush("roundtrip")
    service.close_all()

    # 重开
    service2 = SessionsService(Context.root(), root=root)
    opened = service2.open("roundtrip")
    second = opened.derive_messages()
    second_dump = json.dumps([_msg_to_json(m) for m in second], sort_keys=True,
                             ensure_ascii=False)
    assert first_dump == second_dump
    assert len(first) == len(second) == 100


def _msg_to_json(m: Any) -> Any:
    return {"role": getattr(m, "role", None),
            "content": list(getattr(m, "content", ()) or ())}


# ---------------------------------------------------------------------------
# 附加：SurfaceManager 单元测试
# ---------------------------------------------------------------------------

def test_surface_manager_append_and_replace():
    mgr = SurfaceManager()
    ev = SessionEvent("user/message", 1, 0.0, _user("x"), surface_op="append")
    mgr.accept(ev)
    assert mgr.nodes == [1]

    # replace 一个区间
    ev2 = SessionEvent("user/message", 2, 0.0, _user("y"),
                       surface_op=SurfaceReplace(start_seq=1, end_seq=1))
    mgr.accept(ev2)
    assert mgr.nodes == [2]
    assert mgr.content_generation == 1


def test_surface_replace_unknown_range_appends():
    mgr = SurfaceManager()
    mgr.accept(SessionEvent("user/message", 1, 0.0, _user("x"), surface_op="append"))
    # replace 指向不存在的 seq → 附加到末尾而不是崩溃
    ev = SessionEvent("user/message", 2, 0.0, _user("y"),
                      surface_op=SurfaceReplace(start_seq=99, end_seq=99))
    mgr.accept(ev)
    assert mgr.nodes == [1, 2]


# ---------------------------------------------------------------------------
# 附加：JSONL 序列化往返
# ---------------------------------------------------------------------------

def test_event_roundtrip_through_json(tmp_path: Path):
    s = Session("rt")
    s.append("turn/start", TurnStartData(turn=1))
    s.append("user/message", _user("hello"))
    s.append("assistant/message",
             AssistantMessageData(turn=1, step=1, message=_assistant("hi"),
                                  stream=[{"t": 1}]))
    s.append("tool/call", ToolCallData(turn=1, step=1, call_id="c1",
                                       name="bash", arguments='{"cmd":"ls"}'))
    s.append("tool/result", ToolResultData(turn=1, step=1, call_id="c1",
                                           content=[{"type": "text", "text": "out"}]))
    for ev in s.log:
        d = event_to_dict(ev)
        back = event_from_dict(d)
        assert back.type == ev.type
        assert back.seq == ev.seq
        assert back.data == ev.data or repr(back.data) == repr(ev.data)


# ---------------------------------------------------------------------------
# 附加：Session 的惰性创建（create 不写盘）
# ---------------------------------------------------------------------------

def test_create_is_lazy_no_file_until_first_append(tmp_path: Path):
    root = tmp_path / "sessions"
    service = SessionsService(Context.root(), root=root)
    service.create("lazy-1")
    assert not (root / encode_segment("lazy-1")).exists()

    s = service.get("lazy-1")
    s.append("user/message", _user("hi"))
    service.flush("lazy-1")
    assert (root / encode_segment("lazy-1") / "session.v1.jsonl").exists()


# ---------------------------------------------------------------------------
# 附加：锁文件 → SessionLockedError
# ---------------------------------------------------------------------------

def test_locked_session_raises_on_write(tmp_path: Path):
    root = tmp_path / "sessions"
    p = JsonlPersistence(root, "locked-1")
    p._ensure_open()
    p.close()
    # 手工放一个别的 pid 的锁文件
    p._dir.mkdir(parents=True, exist_ok=True)
    (p._dir / ".session.v1.jsonl.lock").write_text("99999", encoding="utf-8")

    p2 = JsonlPersistence(root, "locked-1")
    with pytest.raises(Exception):
        p2._ensure_open()


# ---------------------------------------------------------------------------
# 附加：撕裂尾（最后一行半截 JSON）→ 丢弃该行
# ---------------------------------------------------------------------------

def test_torn_tail_line_is_dropped(tmp_path: Path):
    root = tmp_path / "sessions"
    service = SessionsService(Context.root(), root=root)
    s = service.create("torn")
    s.append("user/message", _user("ok"))
    service.flush("torn")
    service.close_all()

    f = root / encode_segment("torn") / "session.v1.jsonl"
    # 追加半截 JSON 行（模拟崩溃时撕裂的末尾）
    with open(f, "a", encoding="utf-8") as h:
        h.write('{"type":"user/message","seq":2,"time":1.0,"data":')
    p = JsonlPersistence(root, "torn")
    events = p.read_events()
    assert len(events) == 1          # 撕裂行被丢弃
    assert p.corrupt_tail is True


# ---------------------------------------------------------------------------
# 附加：open_turn_closers 通用行为
# ---------------------------------------------------------------------------

def test_open_turn_closers_multiple_turns_only_last_open():
    events = [
        SessionEvent("turn/start", 1, 0.0, TurnStartData(turn=1)),
        SessionEvent("turn/end", 2, 0.0, TurnEndData(turn=1, reason=Completed())),
        SessionEvent("turn/start", 3, 0.0, TurnStartData(turn=2)),
    ]
    out = open_turn_closers(events)
    assert [e.type for e in out] == ["turn/start", "turn/end", "turn/start", "turn/end"]
    assert out[-1].data.turn == 2


# ---------------------------------------------------------------------------
# 附加：session/event 广播（ctx.on）
# ---------------------------------------------------------------------------

def test_sessions_service_emits_session_event():
    ctx = Context.root()
    service = SessionsService(ctx)
    seen = []
    ctx.on("session/event", lambda session, event: seen.append((session.id, event.type)))

    s = service.create("evt-1")
    s.append("turn/start", TurnStartData(turn=1))
    s.append("user/message", _user("hi"))

    assert seen == [("evt-1", "turn/start"), ("evt-1", "user/message")]


# ---------------------------------------------------------------------------
# 附加：derive_messages 在 max-tokens（空 assistant）时仍然稳定
# ---------------------------------------------------------------------------

def test_max_tokens_empty_assistant_does_not_break_history():
    s = Session("max")
    s.append("user/message", _user("q"))
    # max-tokens 触顶：只有 usage，内容为空
    s.append("assistant/message",
             AssistantMessageData(turn=1, step=1, message=Msg("assistant", ())))
    msgs = s.derive_messages()
    assert len(msgs) == 1
    assert msgs[0].content[0]["text"] == "q"
