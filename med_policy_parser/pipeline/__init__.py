"""PDF 流水线（入站 → 版面结果 → 模板抽取 → 三键绑定 → 草稿 → 写库）。

各子模块按 Phase 4 任务顺序推进：

- ``pdf_layout``       — PDF 入 → 版面 JSON 出（多阶段版式拆解）
- ``template_router``  — 路由到三套医保政策模板，复用 ``layout_pdf`` 不重跑
- ``idempotency``      — (PDF 字节 × 模板 × 版本) SHA-256 幂等键 + SQLite 缓存
"""

from __future__ import annotations

from .idempotency import (
    DEFAULT_CACHE_DB,
    compute_idempotency_key,
    get_hit_count,
    load_or_compute,
    reset_cache,
)
from .pdf_layout import (
    MAX_PDF_BYTES,
    layout_pdf,
    page_text_density,
    PageLayout,
    LayoutResult,
)

__all__ = [
    "DEFAULT_CACHE_DB",
    "MAX_PDF_BYTES",
    "compute_idempotency_key",
    "get_hit_count",
    "layout_pdf",
    "load_or_compute",
    "page_text_density",
    "reset_cache",
    "PageLayout",
    "LayoutResult",
]
