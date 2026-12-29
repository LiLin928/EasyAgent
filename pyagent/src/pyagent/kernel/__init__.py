"""pyagent.kernel — 内核：Context / Service / Fiber / effect / 事件系统。

对应 dsh 的 vendor/cordis/src/。
"""

from .context import Context
from .errors import CordisError, ValidationError
from .events import EventRegistry, event_registry
from .fiber import EffectMeta, EffectSlot, Fiber, FiberState
from .registry import PluginSpec, RegistryService, normalize_plugin
from .scope import Scope, ScopeKey
from .service import Service
from .types import Plugin

__all__ = [
    "Context",
    "CordisError",
    "ValidationError",
    "EventRegistry",
    "event_registry",
    "EffectMeta",
    "EffectSlot",
    "Fiber",
    "FiberState",
    "Plugin",
    "PluginSpec",
    "RegistryService",
    "normalize_plugin",
    "Scope",
    "ScopeKey",
    "Service",
]
