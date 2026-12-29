"""LlmService —— ``ctx.llm``。

对应 dsh: packages/llm/llm/src/index.ts。

- 适配器注册与路由（``register_adapter``，原子注册多路由）
- ``prepare_call(config, signal)``
- ``llm/stream`` waterfall（**adapter 查找发生在终末 continuation**，便于短路/改路由）
- adapter 失败折成终末 ``Finish(reason="error", error=...)`` chunk
"""

from __future__ import annotations

import logging
from typing import Any, AsyncIterator

from pyagent.kernel import CordisError, Service
from pyagent.kernel.events import event_registry

from .adapter import LlmAdapter, PreparedLlmCall
from .errors import LlmError
from .types import (
    Finish,
    LlmCallConfig,
    LlmFailure,
    StreamChunk,
    StreamOptions,
    TokenUsage,
)

logger = logging.getLogger(__name__)

# 注册事件名（供 ctx.on("llm/stream", ...)）
event_registry.register("llm/stream", None)


class LlmService(Service):
    """LLM 适配器注册表 + 调用入口（挂在 ``ctx.llm``）。"""

    def __init__(self, ctx: Any) -> None:
        """初始化 LLM 服务（路由表）。"""
        super().__init__(ctx, "llm")
        self._adapters: dict[str, LlmAdapter] = {}

    # ------------------------------------------------------------------ 注册

    def register_adapter(self, providers: tuple[str, ...],
                         adapter: LlmAdapter) -> Any:
        """原子注册多路由；任一重复 → 整批失败（对应 dsh 的"原子注册"）。"""
        for p in providers:
            if p in self._adapters:
                raise ValueError(f"duplicate route: {p}")

        def execute() -> Any:
            """execute：把多路由写入适配器表。"""
            for p in providers:
                self._adapters[p] = adapter

            def dispose() -> None:
                """dispose：把多路由从适配器表移除。"""
                for p in providers:
                    if self._adapters.get(p) is adapter:
                        self._adapters.pop(p, None)

            return dispose

        return self.ctx.effect(execute, f"llm.register_adapter({','.join(providers)})")

    def find_adapter(self, provider: str) -> LlmAdapter | None:
        """按 provider 找适配器（含通配 *）。"""
        return self._adapters.get(provider) or self._adapters.get("*")

    # ------------------------------------------------------------------ 准备调用

    def prepare_call(self, config: LlmCallConfig, signal: Any = None) -> PreparedLlmCall:
        """准备一次调用（找不到适配器抛 LlmError NO_ADAPTER）。"""
        adapter = self.find_adapter(config.provider)
        if adapter is None:
            raise LlmError(LlmFailure(code="NO_ADAPTER"))
        return adapter.prepare_call(config, signal)

    # ------------------------------------------------------------------ 流式

    async def stream(self, options: StreamOptions) -> AsyncIterator[StreamChunk]:
        """发起流式调用（走 ``llm/stream`` waterfall）。

        对应 dsh: ``LlmService.stream()``。

        - 监听者可以**短路**（不调 next，直接返回自己的流）
        - 监听者可以**改路由**（改 options.model / config.provider 后调 next）
        - adapter 查找发生在 waterfall 的**终末 continuation**
        """
        async def final() -> AsyncIterator[StreamChunk]:
            # 终末 continuation：此时才真正查找 adapter
            """llm/stream waterfall 的终末 continuation：此时才查适配器。"""
            provider = options.config.provider if options.config is not None else "deepseek"
            adapter = self.find_adapter(provider)
            if adapter is None:
                return _error_stream(LlmFailure(code="NO_ADAPTER"))
            return self._adapter_stream(adapter, options)

        async def waterfall_final() -> AsyncIterator[StreamChunk]:
            """把终末 continuation 包成 awaitable。"""
            return await self._dispatch_waterfall(options, final)

        return await waterfall_final()

    async def _dispatch_waterfall(self, options: StreamOptions, final: Any) -> Any:
        """触发 llm/stream waterfall：每个监听者收到 ``(options, next)``。

        监听者可直接返回 AsyncIterator[StreamChunk]（短路），或 await next()。
        """
        events = self.ctx.events
        listeners = events.listeners_of("llm/stream")
        index = -1

        async def nxt() -> Any:
            """waterfall 的 next 链。"""
            nonlocal index
            index += 1
            if index < len(listeners):
                cb = listeners[index]
                result = cb(options, nxt)
                if hasattr(result, "__await__"):
                    result = await result
                return result
            return await final()

        return await nxt()

    async def _adapter_stream(self, adapter: LlmAdapter,
                              options: StreamOptions) -> AsyncIterator[StreamChunk]:
        """调用 adapter.stream；把异常折成终末错误 Finish chunk。"""
        try:
            async for chunk in adapter.stream(options):
                yield chunk
        except Exception as error:  # noqa: BLE001
            # 把"选 adapter/派发/迭代失败"统一折叠为一个终末错误 chunk，
            # 消费者不会看到抛出的异常
            yield Finish(reason="error", error=_normalize_error(error))


# ---------------------------------------------------------------------------
# 错误归一化
# ---------------------------------------------------------------------------


def _normalize_error(error: BaseException) -> LlmFailure:
    """把异常归一化成 LlmFailure（HTTP 状态 → 分类错误）。"""
    if isinstance(error, LlmError):
        return error.failure
    # httpx 的类型（若已安装）：HTTPStatusError 的 status 在 response 上
    status = getattr(error, "status_code", None)
    if status is None:
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None) if response is not None else None
    if isinstance(status, int):
        if status == 429:
            return LlmFailure(code="RATE_LIMIT", status=status, error_chain=str(error))
        if status >= 500:
            return LlmFailure(code="SERVER", status=status, error_chain=str(error))
        if status in (400, 422):
            code = "CONTEXT_WINDOW_EXCEEDED" if "context" in str(error).lower() else "INVALID_REQUEST"
            return LlmFailure(code=code, status=status, error_chain=str(error))
    name = type(error).__name__
    if name in ("TimeoutException", "ReadTimeout"):
        return LlmFailure(code="TIMEOUT", error_chain=str(error))
    if name in ("ConnectError", "TransportError", "RemoteProtocolError"):
        return LlmFailure(code="TRANSPORT", error_chain=str(error))
    return LlmFailure(code="UNKNOWN", error_chain=f"{type(error).__name__}: {error}")


async def _error_stream(failure: LlmFailure) -> AsyncIterator[StreamChunk]:
    """一个只发出错误 finish 的最小流（NO_ADAPTER 等）。"""
    yield Finish(reason="error", error=failure)
