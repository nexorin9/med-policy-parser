"""``GET /api/policies/{pdf_sha256}/sql-preview`` SQL 草稿预览端点。

设计要点
========

- **目的**：医保办主管在 ``POST /confirm`` **前**先**预览**待落库的 SQL 草稿，
  确认字段值、占位符、目标表都符合预期后再交主管点确认。预览端点**绝不写库**——
  所有 INSERT 字段值在 :func:`med_policy_parser.mapping.sql_preview.render_sql_preview`
  中已脱敏为占位（``<EXAMPLE_CLAUSE>`` / ``<EXAMPLE_DRG>`` / ``<sha256>``）。

- **状态门**（与 confirm.py 严格对齐的 6 态生命周期）：

  1. ``pdf_sha256`` 不是 64 位小写 hex → **404** UNKNOWN_POLICY；
  2. ``audit_log-*.jsonl`` 中查无此 pdf_sha256 → **404** UNKNOWN_POLICY
     （说明 PDF 未走 upload，无法预览）；
  3. 当前状态不在 ``{mapped, awaiting_confirm, applied}`` → **409**
     INVALID_TRANSITION（说明上游流水线还没跑到「可预览」阶段，或已失败需重做）；
  4. 缓存中无三链绑定结果（``NO_TRILINK``）→ **404**（极少见：状态被手工写入过
     但缓存被清理——与 confirm.py 共享 NO_TRILINK 语义）。

- **响应**（200）：

  .. code-block:: json

     {
       "pdf_sha256":       "64字符hex",
       "state":            "awaiting_confirm",
       "template_id":      "settlement_field",
       "template_version": "2025-v1",
       "sql":              "-- 预览…\\nINSERT INTO his_policy_rule … ON CONFLICT …",
       "tri_link_count":   N,
       "statement_count":  K,    // sqlglot.parse() 解析出的非 None 语句条数
       "sql_fingerprint":  "64hex" // 去掉 banner 后整段 SQL 的 SHA-256
     }

  ``sql_fingerprint`` 用于客户端核对「同一份 tri_link 是否对应同一份草稿」。

- **凭据位**：所有外部依赖（Config / 缓存库路径）从 ``request.app.state.config``
  读取，路由内不硬编码。

- **安全边界**：仅写 ``audit/`` JSONL（间接经由状态反推读）、``cache/`` SQLite；
  **不**接触任何患者可识别字段；预览 SQL 内的字段值全部为占位。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from ...config import Config
from ...errors import FieldContractViolationError
from ...mapping.sql_preview import (
    count_statements,
    fingerprint_sql_preview,
    render_sql_preview,
)

logger = logging.getLogger("med_policy_parser.web.routes.sql_preview")

router = APIRouter()


# ---------------------------------------------------------------------------
# 内部辅助（与 confirm.py / events.py 同口径）
# ---------------------------------------------------------------------------


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_valid_sha256(value: str) -> bool:
    """64 位小写 hex —— 与 confirm.py / events.py 口径一致。"""
    return isinstance(value, str) and bool(_SHA256_HEX_RE.match(value))


def _cache_path_for(cfg: Config) -> Path:
    """Idempotency 缓存库路径 —— 与 confirm.py 共享。"""
    base = Path(cfg.audit_log_dir) / "cache"
    base.mkdir(parents=True, exist_ok=True)
    return base / "extractions.sqlite"


def _pdf_sha256_in_audit(audit_log_dir: Path, pdf_sha256: str) -> bool:
    """扫描 ``audit_log-*.jsonl``，查找是否含该 pdf_sha256。

    按月切分文件，单文件不大；线性扫描。审计只追加不改写，结构稳定。
    """
    if not audit_log_dir.exists():
        return False
    needle = f'"pdf_sha256": "{pdf_sha256}"'
    for path in sorted(audit_log_dir.glob("audit_log-*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as fp:
                for line in fp:
                    if needle in line:
                        return True
        except OSError:  # pragma: no cover - 文件被并发改名/截断
            logger.warning("audit log scan failed: %s", path)
            continue
    return False


def _lookup_state(audit_log_dir: Path, pdf_sha256: str) -> str:
    """从 ``audit_log-*.jsonl`` 反推当前态（与 confirm.py 完全同口径）。

    状态机反推规则：

    - ``policy_type="transition"`` + ``result="transition"`` 视为一次链上跃迁；
    - ``result="applied"`` → ``applied``；
    - ``result="rolled_back"`` → ``awaiting_confirm``；
    - ``result="failed"`` → ``failed``；
    - ``result="confirmed"`` → ``awaiting_confirm``；
    - 链上跃迁计数 0/1/2/3/4 → ``uploaded/layouted/extracted/mapped/awaiting_confirm``。

    返回 ``PolicyState.value`` 字符串；无任何条目返回 ``"<none>"``。
    """
    if not audit_log_dir.exists():
        return "<none>"

    transitions = 0
    last_apply_result: str | None = None
    last_confirmed = False

    files = sorted(audit_log_dir.glob("audit_log-*.jsonl"))
    for fp in files:
        try:
            with fp.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("pdf_sha256") != pdf_sha256:
                        continue
                    policy_type = entry.get("policy_type", "")
                    result = entry.get("result", "")
                    if policy_type == "transition" and result == "transition":
                        transitions += 1
                    elif result == "applied":
                        last_apply_result = "applied"
                    elif result == "rolled_back":
                        last_apply_result = "rolled_back"
                    elif result == "failed":
                        last_apply_result = "failed"
                    elif result == "confirmed":
                        last_confirmed = True
        except OSError:
            continue

    if last_apply_result == "applied":
        return "applied"
    if last_apply_result == "rolled_back":
        return "awaiting_confirm"
    if last_apply_result == "failed":
        return "failed"
    if last_confirmed:
        return "awaiting_confirm"
    if transitions >= 4:
        return "awaiting_confirm"
    if transitions == 3:
        return "mapped"
    if transitions == 2:
        return "extracted"
    if transitions == 1:
        return "layouted"
    if transitions == 0:
        return "uploaded"
    return "<none>"


def _load_tri_link_and_template(
    cache_db: Path, pdf_sha256: str
) -> tuple[list[dict[str, Any]], str, str] | None:
    """从缓存库扫描 ``extraction.page_layout_ref.pdf_sha256 == pdf_sha256`` 行。

    返回 ``(tri_link, template_id, template_version)``；找不到返回 ``None``。
    缓存表结构见 ``pipeline.idempotency._SCHEMA``。
    """
    if not cache_db.exists():
        return None
    try:
        conn = sqlite3.connect(str(cache_db), check_same_thread=False)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            "SELECT result_json FROM extractions"
        ).fetchall()
    finally:
        conn.close()

    for (result_json,) in rows:
        try:
            payload = json.loads(result_json)
        except (TypeError, json.JSONDecodeError):
            continue
        extraction = payload.get("extraction") or {}
        page_layout_ref = extraction.get("page_layout_ref") or {}
        if page_layout_ref.get("pdf_sha256") == pdf_sha256:
            tri_link = payload.get("tri_link") or []
            template_id = extraction.get("template_id") or ""
            template_version = extraction.get("template_version") or ""
            return tri_link, template_id, template_version
    return None


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@router.get(
    "/api/policies/{pdf_sha256}/sql-preview", include_in_schema=False
)
async def get_sql_preview(
    request: Request, pdf_sha256: str
) -> dict[str, Any]:
    """SQL 草稿预览端点（GET，不写库）。

    404 判定（与 ``events.py`` 一致；与 ``confirm.py`` 的 400 INVALID_PDF_SHA256
    在路径格式校验上口径不同——本端点是**只读预览**而非写操作，404 更贴合
    「pipeline 资源查无」语义）：

        1. 格式非 64hex → 404 UNKNOWN_POLICY
        2. 格式合法但审计中查无此 pdf_sha256 → 404 UNKNOWN_POLICY

    409 判定：

        状态 ∈ {uploaded, layouted, extracted, failed, <none>} → 409
        INVALID_TRANSITION。说明上游流水线尚未完成三链绑定，或已失败需重做。

    200 响应（见模块 docstring）。
    """
    # ---- 1. 格式校验 → 404 ----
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

    # ---- 2. 业务存在性校验（扫审计）→ 404 ----
    if not _pdf_sha256_in_audit(audit_log_dir, pdf_sha256):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "UNKNOWN_POLICY",
                "message": "pdf_sha256 不在流水线中",
                "context": {"pdf_sha256": pdf_sha256},
            },
        )

    # ---- 3. 状态校验 → 409 ----
    current_state = _lookup_state(audit_log_dir, pdf_sha256)
    ALLOWED: tuple[str, ...] = ("mapped", "awaiting_confirm", "applied")
    if current_state not in ALLOWED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "INVALID_TRANSITION",
                "message": (
                    f"当前状态 {current_state!r} 不允许预览 SQL 草稿；"
                    f"仅 {list(ALLOWED)} 可预览"
                ),
                "context": {
                    "current_state": current_state,
                    "allowed_states": list(ALLOWED),
                    "pdf_sha256": pdf_sha256,
                },
            },
        )

    # ---- 4. 从缓存取 tri_link + template_id/version ----
    cache_db = _cache_path_for(cfg)
    loaded = _load_tri_link_and_template(cache_db, pdf_sha256)
    if loaded is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "NO_TRILINK",
                "message": (
                    "缓存中未找到该 pdf_sha256 对应的三链绑定结果"
                    "（需先 upload 走完流水线）"
                ),
                "context": {"pdf_sha256": pdf_sha256},
            },
        )
    tri_link, template_id, template_version = loaded

    # ---- 5. 渲染 SQL 草稿 ----
    try:
        sql_text = render_sql_preview(
            tri_link, pdf_sha256, template_version
        )
    except FieldContractViolationError as exc:
        # 入参形态不合法：业务契约错（不是协议级 4xx）；保留 500 + 上下文
        # 便于运营排查，但不静默吞掉。
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "SQL_PREVIEW_RENDER_FAILED",
                "message": exc.message,
                "context": exc.context or {},
            },
        ) from exc

    statement_count = count_statements(sql_text)
    sql_fingerprint = fingerprint_sql_preview(sql_text)

    return {
        "pdf_sha256": pdf_sha256,
        "state": current_state,
        "template_id": template_id,
        "template_version": template_version,
        "sql": sql_text,
        "tri_link_count": len(tri_link),
        "statement_count": statement_count,
        "sql_fingerprint": sql_fingerprint,
    }
