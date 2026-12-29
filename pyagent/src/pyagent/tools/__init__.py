"""pyagent.tools — 工具：作用域化注册表 + 八段执行流水线。

对应 dsh: packages/core/tools/。
"""

from .builtin import BUILTIN_TOOLS, register_builtin_tools
from .pipeline import Guard, Pipeline, ToolExecution
from .registry import Restriction, ToolLayer, ToolRegistry
from .schedule import GroupOutcome, PlannedCall, run_calls
from .service import ScopedToolsView, ToolsService
from .types import (
    Accept,
    Allow,
    Ask,
    Block,
    Cancel,
    Deny,
    GuardAbstain,
    GuardDeny,
    PostExecuteResult,
    PreToolDecision,
    ToolCallView,
    ToolDefinition,
    ToolOutcome,
    ToolOutputDefinition,
    ToolResultView,
    ToolRunContext,
    new_call_id,
    new_execution_token,
)

__all__ = [
    "BUILTIN_TOOLS",
    "register_builtin_tools",
    "Guard",
    "Pipeline",
    "ToolExecution",
    "Restriction",
    "ToolLayer",
    "ToolRegistry",
    "GroupOutcome",
    "PlannedCall",
    "run_calls",
    "ScopedToolsView",
    "ToolsService",
    "Accept",
    "Allow",
    "Ask",
    "Block",
    "Cancel",
    "Deny",
    "GuardAbstain",
    "GuardDeny",
    "PostExecuteResult",
    "PreToolDecision",
    "ToolCallView",
    "ToolDefinition",
    "ToolOutcome",
    "ToolOutputDefinition",
    "ToolResultView",
    "ToolRunContext",
    "new_call_id",
    "new_execution_token",
]
