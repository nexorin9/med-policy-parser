"""``GET /api/policies/{pdf_sha256}/events`` SSE 端点。

设计要点：

- **404 必须在建立 SSE 流前确定**：扫 ``audit_log-*.jsonl`` 检查 pdf_sha256
  是否在流水线里。EventBus 没有持久化所有历史订阅者的能力，审计是事实之源。
- **订阅 EventBus(pdf_sha256) 频道**：内部 ``asyncio.Queue`` 按 pdf_sha256 隔离；
  产出 ``Event``（render as ``data: ...``）或 ``Heartbeat``
  （render as ``event: heartbeat\\ndata: ...``）。
- **客户端断开由 EventBus.subscribe 内部的 finally 自动清理订阅**：
  ``asyncio.CancelledError`` 经 ``async for`` 透传到 ``subscribe()`` 的 try/finally，
  订阅者从集合中 ``discard``。**不**依赖 ``request.is_disconnected()`` 轮询。
- **Content-Type 必须是 ``text/event-stream``**：禁止 buffering
  （``X-Accel-Buffering: no`` + ``Cache-Control: no-cache``）。

安全边界：

- 仅暴露**已写入审计**的 pdf_sha256（流水线自身产生的）；
- 路径里只携带 64 hex 字符的 SHA-256，不暴露患者可识别字段。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from ..sse import Event, Heartbeat, get_event

logger = logging.getLogger("med_policy_parser.web.routes.events")

router = APIRouter()


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


_HEX_CHARS = frozenset("0123456789abcdef")


def _is_valid_sha256(value: str) -> bool:
    """64 字符小写 hex —— 来自 ``hashlib.sha256(...).hexdigest()``。"""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in _HEX_CHARS for c in value)
    )


def _pdf_sha256_in_audit(audit_log_dir: str, pdf_sha256: str) -> bool:
    """扫描 ``audit_log-*.jsonl`` 文件，查找是否含该 pdf_sha256。

    性能：文件按月切分（``audit/audit_log-YYYY-MM.jsonl``），单文件不大；
    线性扫描即可。审计只追加不改写，结构稳定。
    """
    base = Path(audit_log_dir)
    if not base.exists():
        return False
    needle = f'"pdf_sha256": "{pdf_sha256}"'
    for path in sorted(base.glob("audit_log-*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as fp:
                for line in fp:
                    if needle in line:
                        return True
        except OSError:  # pragma: no cover - 文件被并发改名/截断
            logger.warning("audit log scan failed: %s", path)
            continue
    return False


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@router.get("/api/policies/{pdf_sha256}/events", include_in_schema=False)
async def stream_events(pdf_sha256: str, request: Request) -> StreamingResponse:
    """SSE 流：六态跃迁事件 + 1s 心跳。

    404 判定：

    - 格式非 64 hex → 404（避免下游 NPE / 误用）
    - 格式合法但审计中查无此 pdf_sha256 → 404（说明 PDF 未走流水线）
    """
    # 1. 格式校验
    if not _is_valid_sha256(pdf_sha256):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "UNKNOWN_POLICY",
                "message": "pdf_sha256 格式无效",
                "context": {"pdf_sha256": pdf_sha256},
            },
        )

    # 2. 业务存在性校验（扫审计）
    cfg = request.app.state.config
    audit_log_dir = str(cfg.audit_log_dir)
    if not _pdf_sha256_in_audit(audit_log_dir, pdf_sha256):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "UNKNOWN_POLICY",
                "message": "pdf_sha256 不在流水线中",
                "context": {"pdf_sha256": pdf_sha256},
            },
        )

    # 3. 订阅 EventBus
    bus = get_event()

    async def event_generator() -> AsyncIterator[bytes]:
        # 客户端断开 → CancelledError → EventBus.subscribe 的 finally 清理订阅。
        async for item in bus.subscribe(pdf_sha256):
            if isinstance(item, (Event, Heartbeat)):
                yield item.to_sse().encode("utf-8")

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 禁用 nginx 等代理缓冲
            "Connection": "keep-alive",
        },
    )
