"""并发调度：分类 → 滚动池 → 按序提交。

对应 dsh: packages/core/agent-loop/src/tool-calls.ts:114。

**核心**：dispatch 可以重叠，但**结果严格按模型顺序提交**。
即使第二个调用先完成，也不能先写它的 result —— `commit_ready()` 只在
连续槽位就绪时推进。

对应验收标准（spec 06-tools §12）：
- 第 8 条：按序提交（第二个先完成仍 call1,result1,call2,result2）
- 第 9 条：并发安全缺省独占（is_concurrency_safe 抛错 → 串行）
- 第 11 条：abort 补结果（未启动的 call 有合成 result）
- 第 12 条：工具失败不抛（run_calls 正常返回，result 为 isError）
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .types import ToolOutcome

logger = logging.getLogger(__name__)


@dataclass
class PlannedCall:
    """一个待执行的工具调用（模型产出 → 调度的输入）。"""

    call_id: str
    name: str
    arguments: str = ""               # 原始 JSON 字符串
    args: Any = None                  # 解析后的参数（若调用方已解析）
    block: Any = None                 # 供日志记录的 block（可选）
    # 执行回调：async (planned_call) -> ToolOutcome
    execute: Callable[["PlannedCall"], Awaitable[ToolOutcome]] | None = None
    # 并发分类回调：() -> 'parallel' | 'exclusive'（每次启动前重新分类）
    mode: Callable[[], str] | None = None


@dataclass
class GroupOutcome:
    """一批调用的执行结果。"""

    outcomes: list[ToolOutcome] = field(default_factory=list)
    aborted: bool = False
    started: int = 0


async def run_calls(
    calls: list[PlannedCall],
    *,
    max_parallel: int = 4,
    signal: Any = None,
    append_result: Callable[[PlannedCall, ToolOutcome], None] | None = None,
    append_call: Callable[[PlannedCall], None] | None = None,
    synth_error: Callable[[str], ToolOutcome] | None = None,
) -> GroupOutcome:
    """跑一批工具调用。

    参数：
    - ``append_call(call)``：记录 tool/call（可选；调度器负责按序）
    - ``append_result(call, outcome)``：按模型顺序提交结果（每次提交时调用）
    - ``synth_error(reason)``：合成错误结果（abort 时对未启动/被取消的调用）

    返回 ``GroupOutcome``（outcomes 按调用顺序）。
    """
    n = len(calls)
    slots: list[ToolOutcome | None] = [None] * n
    committed = 0
    started_count = 0
    aborted = False

    def is_aborted() -> bool:
        """信号是否已取消。"""
        return signal is not None and getattr(signal, "is_cancelled", getattr(signal, "cancelled", False))

    async def commit_ready() -> None:
        """只在连续槽位就绪时推进并提交结果（模型顺序）。"""
        nonlocal committed
        while committed < n:
            slot = slots[committed]
            if slot is None:           # 连续槽位尚未就绪 → 停
                break
            call = calls[committed]
            outcome = slot
            if append_result is not None:
                append_result(call, outcome)
            committed += 1

    in_flight: set[asyncio.Task] = set()

    def classify(call: PlannedCall) -> str:
        """分类：parallel | exclusive（mode 抛错 = exclusive）。"""
        if call.mode is None:
            return "exclusive"
        try:
            return call.mode()
        except Exception:
            return "exclusive"

    async def run_one(index: int) -> None:
        """执行一个调用并写回槽位（失败也变成结果）。"""
        call = calls[index]
        if append_call is not None:
            append_call(call)
        if call.execute is None:
            slots[index] = _synth(synth_error, "no execute callback")
            return
        try:
            outcome = await call.execute(call)
        except Exception as exc:  # noqa: BLE001
            # 工具失败是结果，不是异常
            logger.warning("call %s (%s) raised: %s", call.call_id, call.name, exc)
            outcome = _synth(synth_error, f"{type(exc).__name__}: {exc}")
        slots[index] = outcome

    try:
        next_to_start = 0
        while next_to_start < n:
            if is_aborted():
                aborted = True
                break
            # 启动最多 max_parallel 个；每次启动前重新分类
            while next_to_start < n and len(in_flight) < max_parallel:
                if is_aborted():
                    aborted = True
                    break
                idx = next_to_start
                call = calls[idx]
                mode = classify(call)
                if mode == "exclusive" and in_flight:
                    # barrier：等滚动池排空后才启动这个 exclusive 调用
                    await asyncio.gather(*list(in_flight), return_exceptions=True)
                    await commit_ready()
                    if is_aborted():
                        aborted = True
                        break
                next_to_start += 1
                started_count += 1
                task = asyncio.create_task(run_one(idx))
                in_flight.add(task)
                task.add_done_callback(lambda t: in_flight.discard(t))
                # 让已经完成的先提交
                await asyncio.sleep(0)
                await commit_ready()
            if in_flight:
                await asyncio.wait(in_flight, return_when=asyncio.ALL_COMPLETED)
            await commit_ready()
            if aborted:
                break
        if aborted:
            # 未启动的调用 → 合成错误结果
            for idx in range(started_count, n):
                if slots[idx] is None:
                    slots[idx] = _synth(synth_error, "not started: cancelled")
        else:
            # 全部完成后，把任何剩余槽位补上
            for idx in range(n):
                if slots[idx] is None:
                    slots[idx] = _synth(synth_error, "missing outcome")
        await commit_ready()
    except BaseException:
        raise
    finally:
        # 清理未完成任务
        for t in list(in_flight):
            if not t.done():
                t.cancel()
        await asyncio.gather(*in_flight, return_exceptions=True)

    outcomes: list[ToolOutcome] = []
    for idx in range(n):
        o = slots[idx]
        if o is None:
            o = _synth(synth_error, "missing outcome")
        outcomes.append(o)
    return GroupOutcome(outcomes=outcomes, aborted=aborted, started=started_count)


def _synth(synth_error: Callable[[str], ToolOutcome] | None, reason: str) -> ToolOutcome:
    """合成一个错误 ToolOutcome（abort 时未启动的调用）。"""
    if synth_error is not None:
        return synth_error(reason)
    return ToolOutcome(
        call_id="",
        name="",
        value=None,
        content=[{"type": "text", "text": reason}],
        is_error=True,
    )
