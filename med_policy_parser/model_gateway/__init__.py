"""model_gateway — ModelGateway 适配层。

- ``schemas``：Pydantic v2 响应契约（请求 / 响应 / 抽取结果）。
- ``gateway``：OpenAI-compatible 客户端实现（T12 落盘）。
"""

from __future__ import annotations

from .gateway import ModelGateway
from .schemas import (
    CallMetadata,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatResponseFormat,
    ChatUsage,
    ClauseExtractionRequest,
    ClauseExtractionResponse,
)

__all__ = [
    "CallMetadata",
    "ChatMessage",
    "ChatRequest",
    "ChatResponse",
    "ChatResponseFormat",
    "ChatUsage",
    "ClauseExtractionRequest",
    "ClauseExtractionResponse",
    "ModelGateway",
]
