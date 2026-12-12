"""``GET /api/policies/{pdf_sha256}/export`` 审计日志导出端点。

设计要点
========

- **目的**：医保办主管把某份政策 PDF 走完流水线后，按需导出**全链路审计行**——
  包含「哪份 PDF、哪条模板版本、谁 confirm、谁 apply、apply 成功/失败、模型调用
  摘要、失败原因」，供飞检/内审复核时直接落档。

- **输出格式**：query 参数 ``format=csv|jsonl``，缺省 ``csv``。
    - ``csv``：13 列表头 + 每行一份审计条目；与 ``audit.exporter._CSV_COLUMNS``
      严格同源，便于 Excel / Pandas 直接二次处理。
    - ``jsonl``：每行一 JSON 对象，键集合与 ``audit_log._TOP_LEVEL_FIELDS``
      一致，便于 ``jq`` 链式过滤。

- **状态门**（与 ``sql_preview.py`` 对齐）：

  1. ``pdf_sha256`` 非 64 位小写 hex → **404** UNKNOWN_POLICY；
  2. 审计中查无此 ``pdf_sha256`` → **404** UNKNOWN_POLICY
     （说明该 PDF 从未走 upload 流水线，无可导出审计）；
  3. ``format`` 不在 ``{"csv", "jsonl"}`` → **400** INVALID_FORMAT。

  **不**校验当前状态：导出是「事后留痕」动作，uploaded / layouted / extracted /
  mapped / awaiting_confirm / applied / failed 各状态都允许导出（区别于
  ``sql_preview`` 的 409 校验——预览是「事前」，导出是「事后」）。

- **安全边界**：
    - 仅读 ``audit_log-*.jsonl``；不调模型、不写 HIS、不接触任何患者可识别字段；
    - 路径上不出现任何隐私字段——导出物只含 13 列顶层元数据；
    - 凭据位（``Config``）从 ``request.app.state.config`` 取；不硬编码。
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response

from ...audit import export_entries
from ...config import Config
from .sql_preview import _is_valid_sha256, _pdf_sha256_in_audit

logger = logging.getLogger("med_policy_parser.web.routes.export")

router = APIRouter()


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@router.get(
    "/api/policies/{pdf_sha256}/export", include_in_schema=False
)
async def get_export(
    request: Request,
    pdf_sha256: str,
    format: str = "csv",
) -> Response:
    """审计按需导出端点（GET，不写库）。

    Query 参数：
        format   ``csv``（缺省）| ``jsonl``；非法 → 400 INVALID_FORMAT

    状态门：
        1. ``pdf_sha256`` 非 64hex → 404 UNKNOWN_POLICY
        2. 审计中查无此 pdf_sha256 → 404 UNKNOWN_POLICY
        3. ``format`` 非法 → 400 INVALID_FORMAT

    成功响应（200）：
        - Content-Type: ``text/csv; charset=utf-8`` 或
          ``application/x-ndjson; charset=utf-8``
        - Content-Disposition: ``attachment; filename="audit_<sha8>.<ext>"``
        - Body: csv 表头 + 数据 / jsonl 每行 JSON

    说明：导出端点**不**校验当前 lifecycle 状态——它本身是「事后留痕」动作，
    各阶段（uploaded / applied / failed 等）都允许导出。这是与 sql_preview
    端点（事前）的关键差异。
    """
    # ---- 1. 格式校验（先于 sha 校验，让错误信息更精准） ----
    if format not in ("csv", "jsonl"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_FORMAT",
                "message": "format 必须为 'csv' 或 'jsonl'",
                "context": {"format": format, "allowed": ["csv", "jsonl"]},
            },
        )

    # ---- 2. pdf_sha256 格式校验 → 404 ----
    if not _is_valid_sha256(pdf_sha256):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "UNKNOWN_POLICY",
                "message": "pdf_sha256 格式无效",
                "context": {"pdf_sha256": pdf_sha256[:80]},
            },
        )

    cfg: Config = request.app.state.config
    audit_log_dir = Path(cfg.audit_log_dir)

    # ---- 3. 业务存在性校验（扫审计）→ 404 ----
    if not _pdf_sha256_in_audit(audit_log_dir, pdf_sha256):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "UNKNOWN_POLICY",
                "message": "pdf_sha256 不在流水线中",
                "context": {"pdf_sha256": pdf_sha256},
            },
        )

    # ---- 4. 调 export_entries ----
    try:
        text = export_entries(
            audit_log_dir,
            pdf_sha256=pdf_sha256,
            fmt=format,
        )
    except ValueError as exc:  # fmt 非法 / since>until；fmt 已前置校验，理论上
        # 只剩 since/until 触发的；保留 400 兜底便于未来扩展 query 参数。
        logger.warning("export_entries raised ValueError: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_QUERY",
                "message": str(exc),
                "context": {},
            },
        ) from exc
    except OSError as exc:  # 文件读取错误
        logger.exception("audit log read failed: %s", audit_log_dir)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "AUDIT_READ_FAILED",
                "message": f"审计日志读取失败: {exc}",
                "context": {},
            },
        ) from exc

    # ---- 5. 渲染 Response ----
    if format == "csv":
        media_type = "text/csv; charset=utf-8"
        extension = "csv"
    else:
        media_type = "application/x-ndjson; charset=utf-8"
        extension = "jsonl"
    filename = f"audit_{pdf_sha256[:8]}.{extension}"
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
    }
    return Response(content=text, media_type=media_type, headers=headers)
