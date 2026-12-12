"""``POST /api/policies/{pdf_sha256}/confirm`` 主管确认端点。

设计要点
========

- **安全门（先于任何写库动作）**：
    1. ``pdf_sha256`` 必须是 64 位小写 hex —— 否则 ``400``；
    2. ``X-Confirm-User`` 头部**必须存在且非空白** —— 否则 ``401``（不是 409，
       因为这是「身份凭证缺失」，与「业务尚未准备好确认」语义不同）；
    3. 当前状态必须为 ``awaiting_confirm`` —— 否则 ``409``，避免「已经 applied
       又来一次」或「在 mapped 状态就写库」。

- **状态来源**：从 ``audit_log_dir/audit_log-*.jsonl`` 反推当前态。理由是
  upload/confirm 都不在前端保存 Lifecycle 实例；audit 是唯一的**append-only**
  事实源，反推逻辑与 ``log_transition / log_apply / log_confirm`` 的写入顺序
  严格对齐。

- **三键绑定的取数**：扫描 ``cache/extractions.sqlite``，找
  ``extraction.page_layout_ref.pdf_sha256 == <path 参数>`` 的那一行，从中读出
  ``tri_link`` 列表 + ``template_id`` + ``template_version``，再调
  :func:`his_writer.idempotent_write.write_rules` 落库。

- **状态机**：
    1. ``AWAITING_CONFIRM → APPLIED``（先跃迁，写库前）；
    2. 写库成功：再写 ``log_apply(result="applied")``，返回 ``200``；
    3. 写库失败：``APPLIED → AWAITING_CONFIRM``（回退） + 写
       ``log_apply(result="rolled_back" / "failed")`` + 把原始 ``WriteFailedError``
       抛出 → ``ERROR_HTTP_MAP[WRITE_FAILED] = 502``。
    这样保证"看似 applied 实际未落库"的错位永远不出现。

- **凭据位**：所有外部依赖（adapter、template_version、confirm_user）从
  ``Config`` / 请求头读取，**不**硬编码。

- **安全边界**：
    仅写 ``audit/`` 下的 JSONL、``cache/`` 下的 SQLite、HIS 白名单表；
    **不**接触任何患者可识别字段。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status

from ...audit import AuditLogger
from ...config import Config
from ...errors import (
    AppError,
    ConfirmRequiredError,
    InvalidTransitionError,
    WriteFailedError,
)
from ...his_writer.adapter import HisWriterAdapter
from ...his_writer.idempotent_write import write_rules
from ...state_machine.lifecycle import (
    Lifecycle,
    PolicyState,
    TransitionContext,
)
from ..sse import get_event

logger = logging.getLogger("med_policy_parser.web.routes.confirm")


router = APIRouter()


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_valid_sha256(value: str) -> bool:
    """校验 64 位小写 hex；与 pipeline.idempotency.compute_idempotency_key 输出口径一致。"""
    return isinstance(value, str) and bool(_SHA256_HEX_RE.match(value))


def _cache_path_for(cfg: Config) -> Path:
    """Idempotency 缓存库路径 —— 与 audit_log_dir 同级，便于运维一起清理。"""
    base = Path(cfg.audit_log_dir) / "cache"
    base.mkdir(parents=True, exist_ok=True)
    return base / "extractions.sqlite"


def _lookup_state(audit_log_dir: Path, pdf_sha256: str) -> str:
    """从 audit_log-*.jsonl 反推当前状态。

    状态机反推规则（与 ``log_*`` 写入顺序严格对齐）：

    - 每条 ``policy_type="transition"`` + ``result="transition"`` 视为一次链上跃迁；
    - ``result="applied"`` → ``applied``；
    - ``result="rolled_back"`` → ``awaiting_confirm``（写库失败回退）；
    - ``result="failed"`` → ``failed``（写库彻底失败，未回退）；
    - ``result="confirmed"`` → ``awaiting_confirm``（已确认但未 applied）；
    - 链上跃迁计数 0/1/2/3/4 → ``uploaded/layouted/extracted/mapped/awaiting_confirm``。

    返回状态字符串（``PolicyState.value`` 形式）；未找到任何条目返回 ``"<none>"``。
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
    缓存库可能为多个 PDF 共享，因此按 pdf_sha256 反查（不依赖 key）。
    """
    import sqlite3

    if not cache_db.exists():
        return None
    try:
        conn = sqlite3.connect(str(cache_db), check_same_thread=False)
    except sqlite3.Error:
        return None
    try:
        # 缓存表结构见 pipeline.idempotency._SCHEMA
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


@router.post(
    "/api/policies/{pdf_sha256}/confirm", include_in_schema=False
)
async def confirm_policy(
    request: Request,
    pdf_sha256: str,
    x_confirm_user: str | None = Header(default=None, alias="X-Confirm-User"),
) -> dict[str, Any]:
    """主管确认端点：把 awaiting_confirm 状态的政策推进到 applied。

    Headers:
        X-Confirm-User: 主管工号 / 姓名（必填；缺省 401）。

    Returns:
        {
            "pdf_sha256": 64 字符 hex,
            "state":      "applied"  # 写库成功；写库失败则抛出 502
            "applied_count": int,
            "skipped_count": int,
            "error_count":   int,    # 写库失败时为 len(per_entry)
            "confirm_user":  str,
            "per_entry":     [dict], # 每条 tri_link 的处理结果
        }

    Raises:
        400 INVALID_PDF_SHA256     路径参数非 64 位 hex
        401 MISSING_CONFIRM_HEADER X-Confirm-User 缺省
        409 INVALID_TRANSITION     当前状态非 awaiting_confirm
        409 CONFIRM_REQUIRED       confirm_user 空白
        404 NO_TRILINK             缓存中找不到该 pdf_sha256 对应的三链
        502 WRITE_FAILED           HIS 写库失败（已回滚至 awaiting_confirm）
    """
    # ---- 1. 参数校验 ----
    if not _is_valid_sha256(pdf_sha256):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_PDF_SHA256",
                "message": "路径参数 pdf_sha256 必须是 64 位小写 hex",
                "context": {"got": pdf_sha256[:80]},
            },
        )
    if not (x_confirm_user and x_confirm_user.strip()):
        # 头部缺失是"身份凭证缺失"，与"业务尚未准备好"语义不同 → 401 而非 409
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "MISSING_CONFIRM_HEADER",
                "message": "X-Confirm-User 头部不可为空（须为医保办主管工号 / 姓名）",
                "context": {},
            },
        )
    confirm_user = x_confirm_user.strip()

    cfg: Config = request.app.state.config
    bus = get_event()
    audit = AuditLogger(log_dir=cfg.audit_log_dir)

    # ---- 2. 状态检查 ----
    current_state = _lookup_state(Path(cfg.audit_log_dir), pdf_sha256)
    if current_state != "awaiting_confirm":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "INVALID_TRANSITION",
                "message": (
                    f"当前状态 {current_state!r} 不允许 confirm；"
                    "仅 awaiting_confirm 可推进到 applied"
                ),
                "context": {
                    "current_state": current_state,
                    "pdf_sha256": pdf_sha256,
                },
            },
        )

    # ---- 3. 从缓存取 tri_link + template_id/version ----
    cache_db = _cache_path_for(cfg)
    loaded = _load_tri_link_and_template(cache_db, pdf_sha256)
    if loaded is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "NO_TRILINK",
                "message": "缓存中未找到该 pdf_sha256 对应的三链绑定结果（需先 upload）",
                "context": {"pdf_sha256": pdf_sha256},
            },
        )
    tri_link, template_id, template_version = loaded
    if not tri_link:
        # 没有要写库的条目：当前模板的 PDF 内容没有映射出任何 his_rule_code；
        # 视为「不需要落库」，但 confirm 仍可推进（state→applied）以保持闭环一致。
        # 必须同时写 log_apply(result="applied") —— 否则 _lookup_state 后续无法
        # 区分"已 applied 不能再 confirm"和"等待 confirm"两个状态。
        confirm_ts_empty = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            audit.log_confirm(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                confirm_user=confirm_user,
                confirm_ts=confirm_ts_empty,
                clause_count=0,
                mapping_count=0,
            )
        except Exception:  # pragma: no cover - 审计失败不阻塞主路径
            logger.exception("audit.log_confirm failed (empty tri_link)")
        try:
            sm = Lifecycle()
            sm.transition(
                from_state=PolicyState.AWAITING_CONFIRM,
                to_state=PolicyState.APPLIED,
                context=TransitionContext(
                    policy_id=pdf_sha256[:16],
                    confirm_user=confirm_user,
                    actor=confirm_user,
                    note="empty tri_link: no his_rule_code to apply",
                ),
            )
            audit.log_transition(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                from_state="awaiting_confirm",
                to_state="applied",
                actor=confirm_user,
                note="empty tri_link: no-op apply",
            )
        except Exception:  # pragma: no cover
            logger.exception("lifecycle / audit.transition failed (empty tri_link)")
        try:
            audit.log_apply(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                apply_ts=confirm_ts_empty,
                result="applied",
                failed_reason="",
                clause_count=0,
                mapping_count=0,
                confirm_user=confirm_user,
                confirm_ts=confirm_ts_empty,
            )
        except Exception:  # pragma: no cover
            logger.exception("audit.log_apply failed (empty tri_link)")
        bus.publish("applied", pdf_sha256, {"confirm_user": confirm_user})
        return {
            "pdf_sha256": pdf_sha256,
            "state": "applied",
            "applied_count": 0,
            "skipped_count": 0,
            "error_count": 0,
            "confirm_user": confirm_user,
            "per_entry": [],
        }

    # ---- 4. 推进状态机：AWAITING_CONFIRM → APPLIED ----
    sm = Lifecycle()
    try:
        sm.transition(
            from_state=PolicyState.AWAITING_CONFIRM,
            to_state=PolicyState.APPLIED,
            context=TransitionContext(
                policy_id=pdf_sha256[:16],
                confirm_user=confirm_user,
                actor=confirm_user,
                note="主管确认通过，开始落库",
            ),
        )
    except (ConfirmRequiredError, InvalidTransitionError) as exc:
        # 不会发生（已校验），但保持防御性
        raise exc

    # 写 audit.log_confirm（result=confirmed 事件）
    confirm_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        audit.log_confirm(
            policy_id=pdf_sha256[:16],
            pdf_sha256=pdf_sha256,
            template_id=template_id,
            template_version=template_version,
            confirm_user=confirm_user,
            confirm_ts=confirm_ts,
            clause_count=len(tri_link),
            mapping_count=len(tri_link),
        )
    except Exception:  # pragma: no cover - 审计失败不阻塞主路径
        logger.exception("audit.log_confirm failed (transition)")

    bus.publish(
        "applied",
        pdf_sha256,
        {"confirm_user": confirm_user, "clause_count": len(tri_link)},
    )

    # ---- 5. 调 write_rules 落库 ----
    adapter = HisWriterAdapter(config=cfg)
    apply_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        summary = write_rules(
            adapter=adapter,
            tri_link_entries=tri_link,
            pdf_sha256=pdf_sha256,
            template_version=template_version,
            confirm_user=confirm_user,
        )
    except WriteFailedError as exc:
        # 落库失败：回退 APPLIED → AWAITING_CONFIRM，记 audit.apply(failed)
        try:
            sm.roll_back_to_awaiting_confirm(
                from_state=PolicyState.APPLIED,
                policy_id=pdf_sha256[:16],
                reason=exc.message,
                actor=confirm_user,
            )
        except Exception:  # pragma: no cover - 回退失败不应掩盖原 502
            logger.exception("lifecycle.roll_back_to_awaiting_confirm failed")
        try:
            audit.log_apply(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                apply_ts=apply_ts,
                result="rolled_back",
                failed_reason=exc.message,
                clause_count=len(tri_link),
                mapping_count=len(tri_link),
                confirm_user=confirm_user,
                confirm_ts=confirm_ts,
            )
        except Exception:  # pragma: no cover
            logger.exception("audit.log_apply failed (rolled_back)")
        bus.publish(
            "awaiting_confirm",
            pdf_sha256,
            {
                "confirm_user": confirm_user,
                "failed_reason": exc.message,
                "rolled_back": True,
            },
        )
        # 把 exc 重新抛出 → 由 AppError handler → 502
        raise
    except (AppError,) as exc:
        # 其他业务异常（白名单 / 字段契约）：同样回退 + 写失败
        try:
            sm.roll_back_to_awaiting_confirm(
                from_state=PolicyState.APPLIED,
                policy_id=pdf_sha256[:16],
                reason=exc.message,
                actor=confirm_user,
            )
        except Exception:  # pragma: no cover
            logger.exception("lifecycle.roll_back_to_awaiting_confirm failed")
        try:
            audit.log_apply(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                apply_ts=apply_ts,
                result="failed",
                failed_reason=exc.message,
                clause_count=len(tri_link),
                mapping_count=len(tri_link),
                confirm_user=confirm_user,
                confirm_ts=confirm_ts,
            )
        except Exception:  # pragma: no cover
            logger.exception("audit.log_apply failed (failed)")
        bus.publish(
            "awaiting_confirm",
            pdf_sha256,
            {
                "confirm_user": confirm_user,
                "failed_reason": exc.message,
                "rolled_back": True,
            },
        )
        raise
    except Exception as exc:  # noqa: BLE001 - 兜底 500
        # 未知异常：同样回退
        try:
            sm.roll_back_to_awaiting_confirm(
                from_state=PolicyState.APPLIED,
                policy_id=pdf_sha256[:16],
                reason=f"UNEXPECTED: {type(exc).__name__}: {exc}",
                actor=confirm_user,
            )
        except Exception:  # pragma: no cover
            logger.exception("lifecycle.roll_back_to_awaiting_confirm failed (unexpected)")
        try:
            audit.log_apply(
                policy_id=pdf_sha256[:16],
                pdf_sha256=pdf_sha256,
                template_id=template_id,
                template_version=template_version,
                apply_ts=apply_ts,
                result="failed",
                failed_reason=f"UNEXPECTED: {type(exc).__name__}: {exc}",
                clause_count=len(tri_link),
                mapping_count=len(tri_link),
                confirm_user=confirm_user,
                confirm_ts=confirm_ts,
            )
        except Exception:  # pragma: no cover
            logger.exception("audit.log_apply failed (unexpected)")
        bus.publish(
            "awaiting_confirm",
            pdf_sha256,
            {
                "confirm_user": confirm_user,
                "failed_reason": f"UNEXPECTED: {type(exc).__name__}: {exc}",
                "rolled_back": True,
            },
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "APP_ERROR", "message": "confirm 内部错误"},
        ) from exc

    # ---- 6. 成功：写 audit.log_apply(applied) + transition ----
    try:
        audit.log_transition(
            policy_id=pdf_sha256[:16],
            pdf_sha256=pdf_sha256,
            template_id=template_id,
            template_version=template_version,
            from_state="awaiting_confirm",
            to_state="applied",
            actor=confirm_user,
            note=(
                f"applied_count={summary.get('applied_count', 0)} "
                f"skipped_count={summary.get('skipped_count', 0)}"
            ),
        )
    except Exception:  # pragma: no cover
        logger.exception("audit.log_transition failed (applied)")
    try:
        audit.log_apply(
            policy_id=pdf_sha256[:16],
            pdf_sha256=pdf_sha256,
            template_id=template_id,
            template_version=template_version,
            apply_ts=apply_ts,
            result="applied",
            failed_reason="",
            clause_count=len(tri_link),
            mapping_count=len(tri_link),
            confirm_user=confirm_user,
            confirm_ts=confirm_ts,
        )
    except Exception:  # pragma: no cover
        logger.exception("audit.log_apply failed (applied)")

    return {
        "pdf_sha256": pdf_sha256,
        "state": "applied",
        "applied_count": int(summary.get("applied_count", 0)),
        "skipped_count": int(summary.get("skipped_count", 0)),
        "error_count": int(summary.get("error_count", 0)),
        "confirm_user": confirm_user,
        "per_entry": summary.get("per_entry", []),
    }
