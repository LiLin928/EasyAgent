"""pyagent.server — FastAPI + SSE 的 Web 服务。

对应 dsh: packages/host/webserver/、packages/api/gateway/。
"""

from .app import MAX_BODY_BYTES, create_app
from .runtime import WebRuntime
from .service import LOOPBACK_HOSTS, WebServerConfig, WebServerService
from .sse import EventBus, format_heartbeat, format_sse

__all__ = [
    "create_app",
    "MAX_BODY_BYTES",
    "WebRuntime",
    "WebServerConfig",
    "WebServerService",
    "LOOPBACK_HOSTS",
    "EventBus",
    "format_sse",
    "format_heartbeat",
]
