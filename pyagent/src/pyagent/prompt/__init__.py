"""pyagent.prompt — 提示词：系统提示作为历史节点 0。

对应 dsh: packages/core/system-prompt/。
"""

from .assembler import (
    check_complete,
    interpolate,
    join_context_sections,
    render,
    render_context,
    section_text,
    sort_sections,
)
from .service import SystemPromptService
from .types import (
    CONTEXT_ORDERS,
    SECTION_ORDERS,
    ContextSection,
    MultipleCompleteSectionsError,
    PromptAssembly,
    PromptContext,
    PromptSection,
    ToolProviderResult,
)

__all__ = [
    "SystemPromptService",
    "PromptSection",
    "ContextSection",
    "ToolProviderResult",
    "PromptContext",
    "PromptAssembly",
    "MultipleCompleteSectionsError",
    "SECTION_ORDERS",
    "CONTEXT_ORDERS",
    "render",
    "render_context",
    "interpolate",
    "sort_sections",
    "check_complete",
    "section_text",
    "join_context_sections",
]
