"""med_policy_parser.web — FastAPI 应用骨架与 SSE 事件总线。

公开 API：app (FastAPI 实例) / EventBus / app_lifespan (lifespan context manager)。
"""

from __future__ import annotations

from .app import app, app_lifespan
from .sse import EventBus, get_event

__all__ = ["app", "app_lifespan", "EventBus", "get_event"]
