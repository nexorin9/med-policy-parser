"""med_policy_parser.web.routes — FastAPI 路由注册。

按完成顺序挂载：T23 (upload) → T24 (events/SSE) → T25 (confirm) → T26
(sql-preview) → T27 (export)。
"""

from __future__ import annotations

from fastapi import FastAPI


def register_placeholder_routes(app: FastAPI) -> None:
    """挂载路由：T23–T27 全部为真实路由。"""
    # T23: POST /api/policies/upload —— 真实实现
    from .upload import router as upload_router

    app.include_router(upload_router)

    # T24: GET /api/policies/{pdf_sha256}/events —— 真实实现（SSE）
    from .events import router as events_router

    app.include_router(events_router)

    # T25: POST /api/policies/{pdf_sha256}/confirm —— 真实实现（X-Confirm-User + 写库）
    from .confirm import router as confirm_router

    app.include_router(confirm_router)

    # T26: GET /api/policies/{pdf_sha256}/sql-preview —— 真实实现（只读 SQL 草稿）
    from .sql_preview import router as sql_preview_router

    app.include_router(sql_preview_router)

    # T27: GET /api/policies/{pdf_sha256}/export —— 真实实现（CSV / JSONL 导出）
    from .export import router as export_router

    app.include_router(export_router)
