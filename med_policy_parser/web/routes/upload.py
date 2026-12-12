"""``POST /api/policies/upload`` 上传端点。

设计要点：

- **入站**：
    ``multipart/form-data``，含 ``file`` (UploadFile)、``template_id`` (Form)、
    可选 ``policy_type`` / ``source_url`` / ``expected_effective_date``。
- **校验顺序**（按返回 HTTP 状态码重要性排序）：
    1. 字节长度 ≤ ``Config.upload_max_bytes`` —— 超限返回 **413 PDF_TOO_LARGE**；
    2. PDF 魔数 ``%PDF`` —— 错则返回 **400**；
    3. ``template_id`` 在路由白名单内 —— 错则返回 **400 UNKNOWN_TEMPLATE**。
- **幂等键**：(``pdf_bytes`` 的 SHA-256, ``template_id``, ``template_version``)
  三元组作为键，同 PDF 重传 10 次也只跑一次版面拆解 + 模板抽取。
- **命中 (hit=True)**：直接返回既有 ``pdf_sha256``、状态 ``AWAITING_CONFIRM``，
  **不**重跑流水线；不重复发布 SSE 状态事件。
- **未命中 (hit=False)**：跑 ``route_and_extract`` + ``build_tri_link``，得到
  ``extraction`` + ``tri_link``；按顺序发布 SSE 状态事件
  ``UPLOADED → LAYOUTED → EXTRACTED → MAPPED → AWAITING_CONFIRM``，并把每次
  跃迁写入审计。
- **错误翻译**：
    业务异常（``AppError`` 子类）按 ``ERROR_HTTP_MAP`` 翻译；
    其它（``pdfplumber``/``pydantic``/模型/IO）统一 **500**。
- **凭据位**：
    所有外部依赖（模型服务、模型 key、HIS 写库凭据、缓存库路径）均从
    ``Config`` / 环境变量读取，**不**在路由内硬编码。
- **安全边界**：
    仅写 ``audit/`` 下的 JSONL、``cache/`` 下的 SQLite；**不**接触任何
    患者可识别字段。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status

from ...audit import AuditLogger
from ...config import Config
from ...errors import AppError, PdfTooLargeError, UnknownTemplateError
from ...mapping import build_tri_link
from ...pipeline.idempotency import (
    compute_idempotency_key,
    load_or_compute,
)
from ...pipeline.template_router import (
    TEMPLATE_REGISTRY,
    route_and_extract,
)
from ..sse import get_event

logger = logging.getLogger("med_policy_parser.web.routes.upload")


router = APIRouter()


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _cache_path_for(cfg: Config) -> Path:
    """Idempotency 缓存库路径 —— 与 audit_log_dir 同级，便于运维一起清理。"""
    base = Path(cfg.audit_log_dir) / "cache"
    base.mkdir(parents=True, exist_ok=True)
    return base / "extractions.sqlite"


def _template_version_for(template_id: str) -> str:
    """路由层读出模板的 ``template_version``（来自 BaseTemplate）。"""
    template = TEMPLATE_REGISTRY[template_id]
    return template.template_version


def _run_pipeline_sync(
    pdf_bytes: bytes,
    template_id: str,
    template_version: str,
    model_gateway: Any | None = None,
) -> dict[str, Any]:
    """compute_fn 闭包：跑 route_and_extract + build_tri_link，结果打包为 dict。

    返回结构（写库时 JSON 序列化）：
        {
            "extraction": {... TemplateResult.to_dict() ...},
            "tri_link":   [{...}, ...]
        }
    """
    extraction = route_and_extract(
        pdf_bytes, template_id, model_gateway=model_gateway
    )
    clauses = extraction.get("clauses") or []
    pdf_sha256 = extraction.get("page_layout_ref", {}).get("pdf_sha256") or hashlib.sha256(
        pdf_bytes
    ).hexdigest()
    tri_link = build_tri_link(clauses, pdf_sha256)
    return {
        "extraction": extraction,
        "tri_link": tri_link,
    }


def _publish_state_chain(
    bus: Any,
    pdf_sha256: str,
    template_id: str,
    template_version: str,
    policy_type: str,
    clause_count: int,
    mapping_count: int,
) -> None:
    """把 UPLOADED → ... → AWAITING_CONFIRM 五次跃迁作为 SSE 事件发布。"""
    chain = ("uploaded", "layouted", "extracted", "mapped", "awaiting_confirm")
    for state in chain:
        ctx: dict[str, Any] = {
            "template_id": template_id,
            "template_version": template_version,
            "policy_type": policy_type,
        }
        if state == "extracted":
            ctx["clause_count"] = clause_count
        if state == "mapped" or state == "awaiting_confirm":
            ctx["mapping_count"] = mapping_count
        # 路由层在事件循环线程内：直接 await publish_async。
        # publish_async 是 async，本函数不 async — 我们改用 publish() 同步路径，
        # 由 EventBus 检测到事件循环线程后安排异步投递。
        bus.publish(state, pdf_sha256, ctx)


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@router.post("/api/policies/upload", include_in_schema=False)
async def upload_policy(
    request: Request,
    file: UploadFile = File(...),
    template_id: str = Form(...),
    policy_type: str = Form("other"),
    source_url: str = Form(""),
    expected_effective_date: str = Form(""),
) -> dict[str, Any]:
    """上传 PDF 政策文件并完成版面拆解 + 模板抽取 + 三链映射。

    Returns:
        {
            "pdf_sha256": 64 字符 hex,
            "state": "awaiting_confirm"  # 终态；等待人工 confirm 后才会 → applied
            "template_id": "settlement_field" | "catalog_adjustment" | "violation_negative",
            "template_version": "2025-v1",
            "hit": False,  # True 时表示命中幂等缓存
            "clause_count": N,
            "mapping_count": M,
            "tri_link": [{...}, ...]  # 仅在 hit=False 时附带，hit=True 时空列表
        }
    """
    cfg: Config = request.app.state.config
    bus = get_event()
    audit = AuditLogger(log_dir=cfg.audit_log_dir)

    # ---- 1. 读字节 ----
    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "FILE_EMPTY", "message": "上传文件为空"},
        )

    # ---- 2. 大小校验（> 50MB 立即 413）----
    if len(pdf_bytes) > cfg.upload_max_bytes:
        # 先记一条审计，便于追溯过大文件
        try:
            audit.log_transition(
                policy_id="<unknown>",
                pdf_sha256=hashlib.sha256(pdf_bytes).hexdigest(),
                template_id=template_id,
                template_version=_template_version_for(template_id)
                if template_id in TEMPLATE_REGISTRY
                else "<unknown>",
                from_state="<none>",
                to_state="failed",
                actor="system",
                note=f"pdf_too_large size_bytes={len(pdf_bytes)}",
            )
        except Exception:  # pragma: no cover - 审计失败不应掩盖 413
            logger.exception("audit.log_transition failed (pdf_too_large)")
        raise PdfTooLargeError(
            f"PDF 大小 {len(pdf_bytes)} 字节超过上限 {cfg.upload_max_bytes}",
            context={
                "size_bytes": len(pdf_bytes),
                "limit_bytes": cfg.upload_max_bytes,
            },
        )

    # ---- 3. PDF 魔数校验 ----
    if not pdf_bytes.startswith(b"%PDF"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "NOT_A_PDF",
                "message": "上传文件不是合法 PDF（缺少 %PDF 头）",
            },
        )

    # ---- 4. template_id 白名单 ----
    if template_id not in TEMPLATE_REGISTRY:
        # 透传 UnknownTemplateError → ERROR_HTTP_MAP[UNKNOWN_TEMPLATE]=400
        raise UnknownTemplateError(
            f"template_id '{template_id}' is not supported",
            context={"got": template_id, "supported": list(TEMPLATE_REGISTRY.keys())},
        )
    template_version = _template_version_for(template_id)

    # ---- 5. 幂等键 + load_or_compute ----
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    cache_db = _cache_path_for(cfg)
    idempotency_key = compute_idempotency_key(pdf_bytes, template_id, template_version)

    def _compute() -> dict[str, Any]:
        return _run_pipeline_sync(
            pdf_bytes, template_id, template_version, model_gateway=None
        )

    try:
        payload, hit = load_or_compute(idempotency_key, _compute, db_path=cache_db)
    except AppError:
        # 业务异常：审计一次失败跃迁后原样上抛，由全局 AppError handler 翻译 HTTP。
        try:
            audit.log_transition(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                from_state="uploaded",
                to_state="failed",
                actor="system",
                note="AppError raised by pipeline",
            )
        except Exception:  # pragma: no cover
            logger.exception("audit.log_transition failed (AppError)")
        raise
    except Exception as exc:  # noqa: BLE001 - 兜底 500
        try:
            audit.log_transition(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                from_state="uploaded",
                to_state="failed",
                actor="system",
                note=f"UNEXPECTED: {type(exc).__name__}: {exc}",
            )
        except Exception:  # pragma: no cover
            logger.exception("audit.log_transition failed (unexpected)")
        logger.exception("upload pipeline failed unexpectedly")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "APP_ERROR", "message": "上传流水线内部错误"},
        ) from exc

    extraction = payload["extraction"]
    tri_link = payload["tri_link"]
    clauses = extraction.get("clauses") or []
    clause_count = len(clauses)
    mapping_count = len(tri_link)

    # ---- 6. 状态链 + 审计（仅 hit=False 路径）----
    if not hit:
        # 把元信息塞进第一条 UPLOADED 事件
        ctx_first: dict[str, Any] = {
            "template_id": template_id,
            "template_version": template_version,
            "policy_type": policy_type,
            "source_url": source_url,
            "expected_effective_date": expected_effective_date,
            "file_name": file.filename or "",
            "file_size": len(pdf_bytes),
        }
        # EventBus.publish 在事件循环线程内会安排异步投递。
        bus.publish("uploaded", pdf_sha256, ctx_first)
        # 顺序触发后续 4 个状态（由 EventBus 自己调度）
        for state, extra in (
            ("layouted", {}),
            ("extracted", {"clause_count": clause_count}),
            ("mapped", {"mapping_count": mapping_count}),
            (
                "awaiting_confirm",
                {"clause_count": clause_count, "mapping_count": mapping_count},
            ),
        ):
            bus.publish(
                state,
                pdf_sha256,
                {
                    "template_id": template_id,
                    "template_version": template_version,
                    "policy_type": policy_type,
                    **extra,
                },
            )

        # 审计：5 段跃迁（UPLOADED→LAYOUTED→EXTRACTED→MAPPED→AWAITING_CONFIRM）
        try:
            policy_id = pdf_sha256[:16]
            for from_state, to_state in (
                ("<none>", "uploaded"),
                ("uploaded", "layouted"),
                ("layouted", "extracted"),
                ("extracted", "mapped"),
                ("mapped", "awaiting_confirm"),
            ):
                audit.log_transition(
                    policy_id=policy_id,
                    pdf_sha256=pdf_sha256,
                    template_id=template_id,
                    template_version=template_version,
                    from_state=from_state,
                    to_state=to_state,
                    actor="system",
                    note=(
                        f"clause_count={clause_count} mapping_count={mapping_count}"
                        if to_state == "awaiting_confirm"
                        else ""
                    ),
                )
        except Exception:  # pragma: no cover - 审计失败不阻塞主路径
            logger.exception("audit.log_transition failed (chain)")

    return {
        "pdf_sha256": pdf_sha256,
        "state": "awaiting_confirm",
        "template_id": template_id,
        "template_version": template_version,
        "hit": hit,
        "clause_count": clause_count,
        "mapping_count": mapping_count,
        "tri_link": tri_link if not hit else [],
    }
