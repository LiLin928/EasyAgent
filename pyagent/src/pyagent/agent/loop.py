"""TurnLoop —— 默认 agent 驱动器（唯一具体实现）。

对应 dsh: packages/core/agent-loop/src/agent.ts。

- ``Phase`` 三态：idle / maintenance / running（对外 status 只有 idle|running）
- ``kick()`` 主循环：``while await self.turn(): pass``
- ``turn()``：turn/start → 循环 { preStep → step/start → step → step/end → turn-stopping } → turn/end（finally）
- 四个 ★ 细节：空轮次不花模型调用 / max-tokens 粘滞 / 失败补记工具结果 / turn/end 必写
- 唤醒闩存：running 时到达的 wake 先锁存，收敛后重放
- 取消：CancelToken 协作式；cause 归一化
- 重试：agent/request-error 返回 RetryAction(kind='retry') 即重试，不重跑 pre-step/users
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from pyagent.kernel import FiberState
from pyagent.llm import (
    BlockAssembler,
    Finish,
    LlmCallConfig,
    StreamOptions,
    TextBlock,
    ToolCallBlock,
)
from pyagent.session import (
    Aborted,
    AssistantMessageData,
    Blocked,
    Completed,
    Errored,
    MaxTokens,
    StepEndData,
    StepStartData,
    ToolCallData,
    ToolResultData,
    TurnEndData,
    TurnStartData,
    UserMessageData,
)
from pyagent.session.types import TurnEndReason
from pyagent.tools import PlannedCall, run_calls
from pyagent.tools.types import ToolOutcome

from .cancel import CancelToken, Cancelled, aborted_cancel_cause
from .inbox import Inbox
from .types import (
    AgentOptions,
    AgentStatus,
    AssistantStreamEvent,
    CreateAgentOptions,
    EnterDecision,
    IdlePhase,
    Phase,
    PreStepDecision,
    RetryAction,
    RunningPhase,
)

logger = logging.getLogger(__name__)


@dataclass
class TurnCtx:
    """一次 turn 内的共享状态（turn 号等）。"""

    turn: int = 0


class TurnLoop:
    """默认 agent 驱动器（实现 Agent 协议）。

    对应 dsh: packages/core/agent-loop 的 ReactLoopAgent。
    """

    def __init__(self, ctx: Any, options: CreateAgentOptions,
                 owner_ctx: Any = None) -> None:
        # 作用域上下文：self 即 ScopeKey（对应 dsh createScope(loopCtx, this)）
        """创建 TurnLoop：建立作用域 ctx、初始化 inbox/phase 等状态。"""
        self.ctx = ctx.scoped(self)
        self._loop_ctx = ctx
        self.id: str = options.session_id
        self.options = options.options
        self.meta: dict[str, Any] = dict(options.meta or {})
        self._session = None            # 由工厂注入（或 lazy）
        self.inbox = Inbox()
        self.phase: Phase = IdlePhase()
        self._status: AgentStatus = "idle"
        self._driver: asyncio.Task | None = None
        self._disposed = False
        self._retry_attempts = 0
        self._last_turn = 0

        # agent 自身私有（不通过 ctx 暴露）
        self._setup = options.setup

    # ------------------------------------------------------------------ 属性

    @property
    def status(self) -> AgentStatus:
        """对外状态：只有 idle | running。"""
        return self._status

    @property
    def session(self) -> Any:
        """该 agent 绑定的会话。"""
        return self._session

    def attach_session(self, session: Any) -> None:
        """绑定会话（由工厂注入）。"""
        self._session = session

    # ------------------------------------------------------------------ 公开 API

    def send(self, message: Any, target: str = "next-turn", wakeup: bool = True) -> None:
        """统一入口：直接暴露 target 与 wakeup 路由。"""
        if self._disposed:
            return
        self.inbox.push(message, target)          # type: ignore[arg-type]
        self._emit("agent/inbox/inserted", self, message, None)
        if wakeup:
            self.wake()

    def followup(self, message: Any) -> None:
        """发一条下一轮消息（next-turn + 唤醒）。"""
        self.send(message, "next-turn", True)

    def steer(self, message: Any) -> None:
        """发一条下一步消息（next-step + 唤醒）。"""
        self.send(message, "next-step", True)

    def inject(self, message: Any) -> None:
        """注入一条下一步消息，但不唤醒（等当前轮次自然续跑）。"""
        self.send(message, "next-step", False)

    def cancel(self, cause: Any = None, *, keep_inbox: bool = False) -> None:
        """取消：先清队列（除非 keep_inbox），再 cancel token。"""
        if not keep_inbox:
            self.inbox.clear()
        if self.phase.kind == "running" and self.phase.abort is not None:
            self.phase.abort.cancel(cause)

    async def when_idle(self) -> None:
        """等待空闲（简化：轮询 status）。"""
        while self._status == "running":
            await asyncio.sleep(0)

    # ------------------------------------------------------------------ 唤醒闩存

    def wake(self) -> None:
        """唤醒：running 时锁存，否则启动驱动器。"""
        if self.phase.kind == "running":
            self.phase.wake_requested = True
            return
        if self._disposed:
            return
        self._start_driver()

    def _start_driver(self) -> None:
        """启动驱动任务（换新 CancelToken，进入 running 相位）。"""
        if self._driver is not None and not self._driver.done():
            return
        # 换新 CancelToken（旧 token 上锁存的唤醒自动失效）
        self._set_phase(RunningPhase(abort=CancelToken(), turn=self._last_turn,
                                     step=0, wake_requested=False))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 无事件循环：不启动（同步测试直接调用 turn()）
            return
        self._driver = loop.create_task(self.kick())

    # ------------------------------------------------------------------ 驱动主循环

    async def kick(self) -> None:
        """主循环：一轮接一轮；收敛后回到 idle；若 woke 且还有输入则继续。"""
        try:
            while await self.turn():
                pass
        finally:
            phase = self.phase
            last_turn = getattr(phase, "turn", self._last_turn)
            wake_requested = getattr(phase, "wake_requested", False)
            self._set_phase(IdlePhase(last_turn=last_turn))
            if wake_requested and self.inbox.has_pending and not self._disposed:
                self.wake()

    async def _run_turn_sequence(self) -> None:
        """手动驱动一个 turn（无事件循环的同步测试用）。"""
        if self.phase.kind != "running":
            self._set_phase(RunningPhase(abort=CancelToken(), turn=self._last_turn,
                                         step=0, wake_requested=False))
        await self.kick()

    # ------------------------------------------------------------------ 状态机

    def _set_phase(self, phase: Phase) -> None:
        """切换 Phase 并在对外 status 翻转时发 agent/status。"""
        prev = self._status
        self.phase = phase
        # 对外 status：只有 idle | running（maintenance 不算第三种对外状态）
        new_status: AgentStatus = "running" if phase.kind == "running" else "idle"
        self._status = new_status
        if new_status != prev:
            self._emit("agent/status", self, new_status)

    # ------------------------------------------------------------------ turn

    async def turn(self) -> bool:
        """跑一个轮次；返回是否还需要下一轮（还有待处理输入）。

        对应 dsh: agent-loop/src/agent.ts:298 ``turn()``。
        """
        if self.phase.kind != "running":
            self._set_phase(RunningPhase(abort=CancelToken(), turn=self._last_turn,
                                         step=0, wake_requested=False))
        phase = self.phase
        assert phase.kind == "running"
        token: CancelToken = phase.abort
        if token.is_cancelled:
            return False
        turn_no = phase.turn + 1
        self._session.append("turn/start", TurnStartData(turn=turn_no))
        phase.turn = turn_no
        self._last_turn = turn_no
        turn_ends: TurnEndReason | None = None
        target: str = "next-turn"
        tool_recovery: list[ToolResultData] | None = None

        try:
            while True:
                if token.is_cancelled:
                    token.throw_if_aborted()
                step_no = phase.step + 1
                decision = await self.pre_step(target, turn_no, step_no)

                if decision.kind == "reject":
                    turn_ends = Blocked()
                    return False
                if turn_ends is not None and len(decision.messages) == 0:
                    break
                # ★① 空轮次：占住边界但不花模型调用
                if phase.step == 0 and len(decision.messages) == 0:
                    turn_ends = Completed()
                    return False
                if token.is_cancelled:
                    token.throw_if_aborted()

                self._session.append("step/start",
                                     StepStartData(turn=turn_no, step=step_no))
                phase.step = step_no
                tool_recovery = []
                try:
                    step_end = await self.step(decision, turn_no, step_no, tool_recovery)
                    # ★② max-tokens 粘滞：step_end 可能为 None（还欠下一步）
                    if step_end is not None:
                        if turn_ends is None or getattr(turn_ends, "kind", None) != "max-tokens":
                            turn_ends = step_end
                except Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # ★③ 失败也要补记工具结果（否则有 call 无 result → 非法历史）
                    self._flush_recovery(tool_recovery, turn_no, step_no)
                    raise
                finally:
                    self._session.append("step/end",
                                         StepEndData(turn=turn_no, step=step_no))

                if token.is_cancelled:
                    token.throw_if_aborted()
                # 若 step_end 非 None（不再欠工作）且无 next-step 输入 → 终末检查点 + break
                if turn_ends is not None and not self.inbox.next_step:
                    await self._dispatch_serial("agent/turn-stopping",
                                                {"turn": turn_no, "signal": token,
                                                 "agent": self})
                    if token.is_cancelled:
                        token.throw_if_aborted()
                if turn_ends is not None and not self.inbox.next_step:
                    break
                target = "next-step"
        except Cancelled:
            cause = aborted_cancel_cause(token) or {"kind": "user"}
            turn_ends = Aborted(reason=cause)
            raise
        except Exception as exc:  # noqa: BLE001
            cause = aborted_cancel_cause(token)
            if cause is not None:
                turn_ends = Aborted(reason=cause)
                raise
            # 失败结构化（LlmFailure）
            turn_ends = Errored(error=_as_failure_or_dict(exc))
            raise
        finally:
            # ★④ turn/end 必写（任何退出路径）
            if turn_ends is None:
                turn_ends = Completed()
            try:
                self._session.append("turn/end",
                                     TurnEndData(turn=turn_no, reason=turn_ends))
            except Exception:  # noqa: BLE001
                logger.exception("failed to append turn/end")

        if not self.inbox.has_pending:
            return False
        # 新 CancelToken（旧 token 上锁存的唤醒失效）
        phase.abort = CancelToken()
        phase.step = 0
        phase.wake_requested = False
        return True

    # ------------------------------------------------------------------ pre-step

    async def pre_step(self, target: str, turn_no: int, step_no: int) -> PreStepDecision:
        """领取输入并运行 agent/pre-step waterfall。

        默认行为：claim 输入（用户消息）→ enter(messages)。
        waterfall 监听者可返回 RejectDecision 或改写 EnterDecision。
        """
        claimed = self.inbox.claim(target)            # type: ignore[arg-type]
        for m in claimed:
            self._emit("agent/inbox/claimed", self, m, turn_no)

        default = EnterDecision(messages=tuple(claimed))

        async def waterfall_default() -> Any:
            """agent/pre-step 的默认 continuation：接纳已领取的消息。"""
            return default

        result = await self._dispatch_waterfall(
            "agent/pre-step", {"agent": self, "turn": turn_no, "step": step_no,
                               "messages": claimed},
            waterfall_default,
        )
        if result is None:
            return default
        return result

    # ------------------------------------------------------------------ step

    async def step(self, decision: EnterDecision, turn_no: int, step_no: int,
                   tool_recovery: list[ToolResultData]) -> TurnEndReason:
        """执行一步：改路由 → prepare → 流式 → assistant/message → 工具。

        对应 dsh: agent-loop/src/agent.ts:400 ``step()``。

        **重试**：``agent/request-error`` waterfall 返回 ``RetryAction(kind='retry')``
        时，循环 ``continue``（不重跑 pre-step、不重复追加 user 消息）。
        """
        self._retry_attempts = 0
        entered = False

        while True:
            # 2. 允许插件改路由（agent/request waterfall）
            base_config = LlmCallConfig(
                provider=self.options.provider,
                model=self.options.model,
            )
            config = await self._dispatch_waterfall(
                "agent/request",
                {"agent": self, "turn": turn_no, "step": step_no, "config": base_config},
                lambda: base_config,
            )
            if config is None:
                config = base_config

            # 3. 准备调用（绑定一代 adapter）
            try:
                prepared = self._llm().prepare_call(config, self._signal())
            except Exception as exc:  # noqa: BLE001
                # NO_ADAPTER 等 → 请求错误处理（可重试）
                retry, failure = await self._handle_request_error(exc)
                if retry:
                    continue
                return Errored(error=failure)

            # 4. 取消则都不提交
            self._signal().throw_if_aborted()

            # 4b. system prompt（可选：M8 才实现；try_resolve）
            await self._reconcile_system()

            # 5. 追加接纳的用户消息（仅首次尝试 —— 重试不重复 user）
            if not entered:
                for msg in decision.messages:
                    self._session.append("user/message", UserMessageData(message=msg))
                entered = True

            # 6. 冻结请求 = derive_messages()
            messages = self._session.derive_messages()

            # 7. 流式
            assembler = BlockAssembler()
            tools = self._tool_schemas()
            options = StreamOptions(
                model=config.model,
                messages=tuple(messages),
                tools=tuple(tools),
                max_tokens=config.max_tokens,
                temperature=config.temperature,
                config=prepared.config,      # 用物化后的 config（与 prepared 一致）
                signal=self._signal(),
            )

            stream_error: BaseException | None = None
            try:
                self._signal().throw_if_aborted()
                async for chunk in _stream_with_cancel(prepared.stream(options),
                                                       self._signal()):
                    assembler.accept(chunk)
                    self._emit("agent/assistant-stream", self, chunk)
                    if self._signal().is_cancelled:
                        break
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                stream_error = exc

            # 处理错误：流异常 / finish chunk 的 error / finish 的 error
            failure = None
            if stream_error is not None:
                failure = _as_failure(stream_error)
            elif assembler.error is not None:
                failure = assembler.error
            elif assembler.reason == "error":
                failure = _as_failure(RuntimeError("model request failed"))

            if failure is not None:
                retry, failure = await self._handle_request_error_failure(failure)
                if retry:
                    continue
                # 非可重试 → 记录 attempt 并返回错误
                self._session.append("assistant/attempt", _attempt_data(turn_no, step_no))
                return Errored(error=failure)

            blocks, reason = assembler.finish()

            # 8. 提交 assistant/message（内嵌 stream 保证可重放）
            from pyagent.llm import AssistantMessage
            assistant_msg = AssistantMessage(content=tuple(blocks))
            assistant_msg = _maybe_mark_interrupted(assistant_msg, self._signal().is_cancelled)
            self._session.append(
                "assistant/message",
                AssistantMessageData(turn=turn_no, step=step_no,
                                     message=assistant_msg, stream=None),
            )

            if self._signal().is_cancelled:
                return Aborted(reason=aborted_cancel_cause(self._signal()) or {"kind": "user"})

            # 9. 工具调用
            tool_calls = [b for b in blocks if getattr(b, "type", "") == "tool-call"]
            if tool_calls:
                await self._run_tool_calls(tool_calls, turn_no, step_no, tool_recovery)
                # 有工具调用 → 还欠一次"模型对工具结果的回应"：返回 None 表示继续下一步
                if reason == "max-tokens":
                    # 仍记录 max-tokens（但继续下一步）；用 None 继续，粘滞在 turn 里
                    self._pending_max_tokens = True
                return None

            # 决定本步结束原因（不再欠工作）
            if reason == "max-tokens" or getattr(self, "_pending_max_tokens", False):
                self._pending_max_tokens = False
                return MaxTokens()
            return Completed()

    # ------------------------------------------------------------------ 工具

    async def _run_tool_calls(self, tool_calls: list[ToolCallBlock], turn_no: int,
                              step_no: int, tool_recovery: list[ToolResultData]) -> None:
        """把模型的 tool-call 块转成 PlannedCall 并交给 run_calls。"""
        tools_svc = self._tools()
        scope = self  # 本 agent 的 scope key

        planned: list[PlannedCall] = []
        for b in tool_calls:
            call_id = b.id or f"call-{len(planned)}"
            name = b.name
            arguments = b.arguments
            try:
                import json
                args = json.loads(arguments) if arguments else {}
            except Exception:
                args = {}

            def make_exec(cid=call_id, nm=name, ar=arguments, args_=args):
                """为单个 tool-call 构造执行回调（走 tools 流水线）。"""
                async def execute(call: PlannedCall) -> ToolOutcome:
                    """执行一个 PlannedCall：调用 tools 服务并返回 ToolOutcome。"""
                    outcome = await tools_svc.execute(
                        nm, args_, call_id=cid, agent=self, signal=self._signal(),
                        session=self._session, turn=turn_no, step=step_no,
                        scope=scope, runner=self._runner_record,
                    )
                    return outcome
                return execute

            def make_mode(nm=name, args_=args):
                """构造并发分类回调（每次启动前重新分类）。"""
                def mode() -> str:
                    """返回该调用的并发模式：parallel 或 exclusive。"""
                    defn = tools_svc.get(nm, scope)
                    if defn is None:
                        return "exclusive"
                    return tools_svc.execution_mode(defn, args_, scope)
                return mode

            planned.append(PlannedCall(
                call_id=call_id,
                name=name,
                arguments=arguments,
                args=args,
                execute=make_exec(),
                mode=make_mode(),
            ))

        def append_call(call: PlannedCall) -> None:
            # tool/call 事件（由 service runner 记；这里不重复）
            """记录 tool/call（由 service runner 负责，这里不重复）。"""
            pass

        def append_result(call: PlannedCall, outcome: ToolOutcome) -> None:
            # 按序提交：写 tool/result 事件
            """按序提交：写 tool/result 事件（失败则暂存 recovery）。"""
            data = ToolResultData(
                turn=turn_no, step=step_no, call_id=call.call_id,
                content=list(outcome.content) if outcome.content else [],
                is_error=outcome.is_error or None,
            )
            try:
                self._session.append("tool/result", data)
            except Exception:  # noqa: BLE001
                tool_recovery.append(data)

        def synth_error(reason: str) -> ToolOutcome:
            """合成一个 is_error 的 ToolOutcome（abort 时未启动的调用用）。"""
            return ToolOutcome(
                call_id="", name="", value=None,
                content=[{"type": "text", "text": reason}],
                is_error=True,
            )

        await run_calls(
            planned,
            max_parallel=self.options.max_parallel_tool_calls,
            signal=self._signal(),
            append_call=append_call,
            append_result=append_result,
            synth_error=synth_error,
        )

    def _runner_record(self, type_: str, run_ctx: Any, definition: Any, args: Any) -> None:
        """工具服务回调：记录 tool/call 事件（先记录再执行）。"""
        if type_ != "tool/call":
            return
        try:
            self._session.append("tool/call", ToolCallData(
                turn=self.phase.turn if self.phase.kind == "running" else 0,
                step=self.phase.step if self.phase.kind == "running" else 0,
                call_id=run_ctx.call_id,
                name=definition.name,
                arguments=_dump_args(args),
            ))
        except Exception:  # noqa: BLE001
            logger.exception("failed to append tool/call")

    # ------------------------------------------------------------------ 辅助

    def _flush_recovery(self, tool_recovery: list[ToolResultData] | None,
                        turn_no: int, step_no: int) -> None:
        """把失败时暂存的待补工具结果写回日志。"""
        if not tool_recovery:
            return
        for data in tool_recovery:
            try:
                self._session.append("tool/result", data)
            except Exception:  # noqa: BLE001
                pass
        tool_recovery.clear()

    async def _reconcile_system(self) -> None:
        """system prompt 协调：按本 agent 的作用域渲染（scoped 段落可覆盖 global）。

        传 ``scope=self``（scoped prompt section 生效）与 ``prompt_ctx``（cwd 等上下文）。
        """
        sp = self._loop_ctx.try_resolve("system_prompt")
        if sp is None:
            return
        try:
            from pyagent.prompt.types import PromptContext
            pctx = PromptContext(agent=self, session=self._session,
                                 cwd=(self.meta or {}).get("cwd"))
            await sp.reconcile_system(self._session, scope=self, prompt_ctx=pctx)
        except Exception:  # noqa: BLE001
            logger.debug("reconcile_system skipped", exc_info=True)

    def _llm(self) -> Any:
        """取 llm 服务。"""
        return self._loop_ctx.resolve("llm")

    def _tools(self) -> Any:
        """取 tools 服务。"""
        return self._loop_ctx.resolve("tools")

    def _tool_schemas(self) -> list[Any]:
        """取本 agent 可见的工具 schema（失败返回空）。"""
        try:
            return self._tools().schemas(self)
        except Exception:  # noqa: BLE001
            return []

    def _signal(self) -> CancelToken:
        """当前轮次的取消令牌（idle 时返回新令牌）。"""
        if self.phase.kind == "running":
            return self.phase.abort
        return CancelToken()

    def _emit(self, name: str, *args: Any) -> None:
        """向 loop ctx 发事件（异常只记日志，不影响主流程）。"""
        try:
            self._loop_ctx.emit(name, *args)
        except Exception:  # noqa: BLE001
            logger.exception("emit %s failed", name)

    async def _dispatch_waterfall(self, name: str, payload: dict[str, Any],
                                  default: Any) -> Any:
        """waterfall 派发：监听者收到 (payload, next)。"""
        events = self._loop_ctx.events
        listeners = events.listeners_of(name)
        index = -1

        async def nxt() -> Any:
            """waterfall 的 next 链：依次调用监听者，最后调用 default。"""
            nonlocal index
            index += 1
            if index < len(listeners):
                cb = listeners[index]
                result = cb(payload, nxt)
                if hasattr(result, "__await__"):
                    result = await result
                return result
            result = default()
            if hasattr(result, "__await__"):
                result = await result
            return result

        return await nxt()

    async def _dispatch_serial(self, name: str, payload: Any) -> Any:
        """派发 serial 事件（异常只记日志）。"""
        try:
            return await self._loop_ctx.events.serial(name, payload)
        except Exception:  # noqa: BLE001
            logger.exception("serial %s failed", name)
            return None

    async def _handle_request_error(self, exc: BaseException) -> tuple[bool, Any]:
        """处理请求异常（prepare_call 抛出）：返回 (是否重试, failure)。

        对应 dsh: ``agent/request-error`` waterfall。
        """
        return await self._handle_request_error_failure(_as_failure(exc))

    async def _handle_request_error_failure(self, failure: Any) -> tuple[bool, Any]:
        """跑 agent/request-error waterfall；监听者返回 RetryAction(kind='retry') 即重试。

        返回 (should_retry, failure)。
        """
        payload = {
            "agent": self,
            "failure": failure,
            "signal": self._signal(),
            "turn": self.phase.turn if self.phase.kind == "running" else 0,
            "attempt": self._retry_attempts,
        }
        result = await self._dispatch_waterfall(
            "agent/request-error", payload,
            lambda: None,
        )
        if result is not None and getattr(result, "kind", None) == "retry":
            self._retry_attempts += 1
            # 重试前检查上限（配置由 agent_plugin 提供；缺省硬上限 10）
            limit = 10
            policy = self._loop_ctx.try_resolve("agent_retry_policy")
            if isinstance(policy, dict):
                try:
                    limit = int(policy.get("max_retries", limit))
                except Exception:  # noqa: BLE001
                    pass
            if self._retry_attempts > limit:
                return False, failure
            return True, failure
        return False, failure


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _as_failure(exc: BaseException) -> Any:
    """把异常转成 LlmFailure（若已是 LlmError 取其 failure）。"""
    try:
        from pyagent.llm.errors import LlmError
        if isinstance(exc, LlmError):
            return exc.failure
    except Exception:  # noqa: BLE001
        pass
    from pyagent.llm.types import LlmFailure
    return LlmFailure(code="UNKNOWN", error_chain=f"{type(exc).__name__}: {exc}")


def _attempt_data(turn_no: int, step_no: int) -> Any:
    """构造一条 AssistantAttemptData（失败 attempt 的日志记录）。"""
    from pyagent.session.types import AssistantAttemptData
    return AssistantAttemptData(turn=turn_no, step=step_no, stream=[])


def _as_failure_or_dict(exc: BaseException) -> Any:
    """把异常转成 LlmFailure（用于 turn/end 的 Errored）。"""
    return _as_failure(exc)


async def _stream_with_cancel(agen: Any, signal: CancelToken):
    """协作式取消地迭代异步流：在 anext() 与 signal.wait() 之间竞争。

    CancelToken 是协作式的——单靠标志位无法打断 await 中的读取。
    这里用 asyncio.wait(FIRST_COMPLETED) 让取消能"抢跑"，
    之后主动 aclose() 关闭源流（adapter 的清理逻辑会执行）。
    """
    anext = agen.__aiter__().__anext__
    cancel_waiter: asyncio.Task | None = None
    while True:
        if signal.is_cancelled:
            break
        it_task = asyncio.ensure_future(anext())
        cancel_waiter = asyncio.ensure_future(signal.wait())
        done, pending = await asyncio.wait({it_task, cancel_waiter},
                                           return_when=asyncio.FIRST_COMPLETED)
        if cancel_waiter in done and signal.is_cancelled:
            if not it_task.done():
                it_task.cancel()
            try:
                await it_task
            except BaseException:  # noqa: BLE001
                pass
            break
        cancel_waiter.cancel()
        try:
            chunk = it_task.result()
        except StopAsyncIteration:
            break
        yield chunk
    # 清理
    aclose = getattr(agen, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:  # noqa: BLE001
            pass


def _maybe_mark_interrupted(msg: Any, cancelled: bool) -> Any:
    """若已取消，则把 assistant 消息标记为 interrupted。"""
    if not cancelled:
        return msg
    from dataclasses import replace
    return replace(msg, interrupted=True)


def _dump_args(args: Any) -> str:
    """把工具参数转成 JSON 字符串（失败退化为 str）。"""
    import json
    try:
        return json.dumps(args, ensure_ascii=False)
    except Exception:
        return str(args)


def scope_call_id(block: Any) -> str:  # pragma: no cover - placeholder
    """从 tool-call 块取 call id（缺失时用占位）。"""
    return getattr(block, "id", "") or "call-0"
