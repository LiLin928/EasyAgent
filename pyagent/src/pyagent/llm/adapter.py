"""LlmAdapter 基类 + PreparedLlmCall。

对应 dsh: packages/llm/llm/src/index.ts ``LlmAdapter`` / ``prepareCall``。

**唯一必需实现的方法**是 ``stream()``。

``prepare_call`` 的两条硬约束（规格 04-llm §4.1）：
1. ``PreparedLlmCall.stream()`` **只能调用一次**（再调 → ``INVALID_PREPARED_CALL``）
2. ``options.config`` 必须等于 ``config``（防止"物化的默认值"与"实际发送的请求"漂移）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, ClassVar, Optional

from .errors import SnapshotError
from .types import (
    DEFAULT_RETRY,
    LlmCallConfig,
    ModelCapability,
    ModelInfo,
    RetryPolicy,
    StreamOptions,
)


class PreparedLlmCall:
    """一次已准备好的调用 —— 绑定了一代 adapter 能力。

    对应 dsh: ``PreparedLlmCall``。由 ``adapter.prepare_call(config, signal)`` 返回。

    约束：
    - ``stream(options)`` **只能调用一次**
    - ``options.config`` 必须等于 ``self.config``
    """

    def __init__(
        self,
        *,
        config: LlmCallConfig,
        context_window: int,
        adapter_defaults: dict[str, bool],
        impl: Any,
    ) -> None:
        """构造已准备好的调用（绑定 config / 上下文窗口 / 默认值）。"""
        self.config = config
        self.context_window = context_window
        # 记录哪些字段是适配器补的（如 {"max_tokens": True}）
        self.adapter_defaults = adapter_defaults
        self._impl = impl              # adapter 自身（提供 .stream(options)）
        self._dispatched = False

    def stream(self, options: StreamOptions) -> AsyncIterator[Any]:
        """发起一次流；**只能调用一次**。"""
        if self._dispatched:
            raise SnapshotError("INVALID_PREPARED_CALL",
                                "prepared call may only be dispatched once")
        self._dispatched = True
        if options.config is not None and options.config != self.config:
            raise SnapshotError("INVALID_PREPARED_CALL",
                                "stream options config must equal the prepared config")
        return self._impl.stream(options)


class LlmAdapter:
    """LLM 适配器基类（对应 dsh ``LlmAdapter``）。

    **唯一必需实现**：``stream(options)`` 返回 ``AsyncIterator[StreamChunk]``。
    """

    providers: ClassVar[tuple[str, ...]] = ()

    # ------------------------------------------------------------------ 必需

    def stream(self, options: StreamOptions) -> AsyncIterator[Any]:  # pragma: no cover
        """发起流式调用：子类必须实现（唯一必需方法）。"""
        raise NotImplementedError("LlmAdapter.stream must be implemented")

    # ------------------------------------------------------------------ 可选

    def list_models(self) -> list[ModelInfo]:
        """返回模型目录（可选，只是建议，不是路由白名单）。"""
        return []

    def resolve_model(self, model: str) -> ModelCapability | None:
        """解析模型能力（可选）。"""
        return None

    def retry_policy(self) -> RetryPolicy:
        """返回该适配器的重试策略（默认 DEFAULT_RETRY）。"""
        return DEFAULT_RETRY

    def prepare_call(self, config: LlmCallConfig, signal: Any = None) -> PreparedLlmCall:
        """默认实现：resolve_model + 绑定同一个 adapter。

        子类可覆盖，但**默认足够**（dsh 的默认实现就是 resolveModel + stream）。
        """
        cap = self.resolve_model(config.model) or ModelCapability()
        defaults: dict[str, bool] = {}
        if config.max_tokens is None:
            defaults["max_tokens"] = True
        if config.temperature is None:
            defaults["temperature"] = True
        # 把默认值物化到 config（adapter_defaults 记录哪些字段是补的）
        effective = LlmCallConfig(
            provider=config.provider,
            model=config.model,
            max_tokens=config.max_tokens if config.max_tokens is not None
            else cap.default_max_tokens,
            temperature=config.temperature if config.temperature is not None else 0.0,
            reasoning_effort=config.reasoning_effort,
        )
        # 降级：重跑 prepare_call 时用 effective config 做一致性校验
        return PreparedLlmCall(
            config=effective,
            context_window=cap.context_window,
            adapter_defaults=defaults,
            impl=self,
        )
