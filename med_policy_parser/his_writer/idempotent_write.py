"""HIS 写库主入口（第三关）：参数化 ``INSERT ... ON CONFLICT DO NOTHING``。

设计要点
========

1. **三道闸** — 写库前先过 :func:`whitelist.assert_table_allowed`，再走
   :class:`HisWriterAdapter.execute` 拿到的参数化执行路径；调用方不直接
   ``conn.execute``。任意一道闸失败都不允许落库。

2. **结构化拼装而非 f-string** — 关键字（表名 / 列名）用字符串字面量，
   **值**一律走 SQLAlchemy ``:name`` 参数占位符 + ``conn.execute(sql, params)``，
   禁 f-string 拼接，禁字符串拼装 VALUES。

3. **幂等语义** — ``ON CONFLICT (rule_code, clause_no) DO NOTHING``
   与 HIS 端表 ``PRIMARY KEY (rule_code, clause_no)`` 配套；同键重传
   时 SQLite / PostgreSQL / SQL Server 行为一致：rowcount=0 表示「已存在」，
   write_rules 把 rowcount=0 计为 ``skipped``，rowcount>=1 计为 ``applied``。

4. **失败聚合而非短路** — 任意一条 tri_link 写库失败（``WriteFailedError`` /
   ``WhitelistViolationError`` / ``FieldContractViolationError``）都先落
   ``per_entry[i].failed_reason`` 再继续处理后续条目；最终 ``error_count > 0``
   时整体抛 :class:`WriteFailedError`，``context`` 带 ``pdf_sha256`` /
   ``per_entry`` 供 audit 链定位。

5. **目标编码以 JSON 文本入库** — ``target_codes`` 是 list[str]，按
   ``json.dumps(..., ensure_ascii=False)`` 序列化；HIS 端可按
   ``JSON_VALUE(target_codes, '$[0]')``（SQL Server 2016+）或
   ``json_extract(target_codes, '$[0]')``（SQLite / PostgreSQL）解析。
   草稿层 sql_preview 已用 ``<EXAMPLE_DRG>`` 占位，**写库层用真实值**——这是
   「草稿不落数、写库落数」的有意分工（避免主管屏幕上泄露编码明细）。

6. **confirm_user 必传** — 空字符串 / 纯空白 / 非 str 均抛
   :class:`ConfirmRequiredError`（HTTP 409），由 web / 主管确认层在调用前
   注入已点确认的工号 / 姓名；不依赖隐式默认。

7. **不写患者可识别明细** — 整个落库字段集限定为政策规则 / grouper 版本 /
   结算清单字段规范，**不**含住院号 / 就诊号 / 身份证号 / 医保号 / 患者化名
   等任何可识别字段。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..errors import (
    ConfirmRequiredError,
    FieldContractViolationError,
    WhitelistViolationError,
    WriteFailedError,
)
from .adapter import HisWriterAdapter
from .whitelist import assert_table_allowed

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 公开常量
# ---------------------------------------------------------------------------

# 单条 INSERT 涉及的全部列。顺序与 mapping.sql_preview.PREVIEW_COLUMNS 一致，
# 但此处是「实际落库」语义，target_codes 走 JSON 文本而不是数组。
WRITE_COLUMNS: tuple[str, ...] = (
    "rule_code",
    "clause_no",
    "grouper_version",
    "his_target_table",
    "target_codes",
    "pdf_sha256",
    "template_version",
)

# ON CONFLICT 唯一键；与 mapping.sql_preview.CONFLICT_COLUMNS 同步。
CONFLICT_COLUMNS: tuple[str, ...] = ("rule_code", "clause_no")


# ---------------------------------------------------------------------------
# 入参校验
# ---------------------------------------------------------------------------


def _validate_top_level(
    tri_link_entries: Any,
    pdf_sha256: Any,
    template_version: Any,
) -> None:
    if not isinstance(tri_link_entries, list):
        raise FieldContractViolationError(
            "write_rules expects list[dict] for tri_link_entries",
            context={"got_type": type(tri_link_entries).__name__},
        )
    if not isinstance(pdf_sha256, str) or not pdf_sha256.strip():
        raise FieldContractViolationError(
            "write_rules requires non-empty pdf_sha256",
            context={"pdf_sha256_repr": repr(pdf_sha256)},
        )
    if not isinstance(template_version, str) or not template_version.strip():
        raise FieldContractViolationError(
            "write_rules requires non-empty template_version",
            context={"template_version_repr": repr(template_version)},
        )


def _validate_entry_shape(entry: Any, index: int) -> None:
    """与 mapping.sql_preview._validate_entry 保持一致——上游已校验，
    此处仍做一次防御（防止 web 层绕过 sql_preview 直接调本函数）。"""
    if not isinstance(entry, dict):
        raise FieldContractViolationError(
            "tri_link entry must be a dict",
            context={"index": index, "got_type": type(entry).__name__},
        )
    for required in (
        "clause_no",
        "grouper_version",
        "his_rule_code",
        "his_target_table",
        "target_codes",
    ):
        if required not in entry:
            raise FieldContractViolationError(
                f"tri_link entry missing required field '{required}'",
                context={"index": index, "entry_keys": sorted(entry.keys())},
            )


# ---------------------------------------------------------------------------
# 单条 INSERT 构造
# ---------------------------------------------------------------------------


def _build_insert_sql(table: str) -> str:
    """构造单条 INSERT SQL（参数化占位符 + ON CONFLICT DO NOTHING）。

    表名来自 ``assert_table_allowed`` 的返回值（已经过 trim + lower-case + 白名单校验），
    不会以用户输入直拼——仅作 SQL 关键字插入。值字段走 ``:name`` 占位。
    """
    # 关键字字面量（不接 f-string 用户内容）；值字段全部用占位符。
    columns_csv = ", ".join(WRITE_COLUMNS)
    placeholders = ", ".join(f":{col}" for col in WRITE_COLUMNS)
    return (
        f"INSERT INTO {table} ({columns_csv}) "
        f"VALUES ({placeholders}) "
        f"ON CONFLICT ({', '.join(CONFLICT_COLUMNS)}) DO NOTHING"
    )


def _build_params(
    entry: dict[str, Any],
    table: str,
    pdf_sha256: str,
    template_version: str,
) -> dict[str, Any]:
    """构造单条 INSERT 的绑定参数字典。target_codes 序列化为 JSON 文本。"""
    return {
        "rule_code": entry["his_rule_code"],
        "clause_no": entry["clause_no"],
        "grouper_version": entry["grouper_version"],
        "his_target_table": table,
        # target_codes 是 list[str]；json.dumps(ensure_ascii=False) 保证中文编码不被转义
        "target_codes": json.dumps(
            list(entry["target_codes"] or []), ensure_ascii=False
        ),
        "pdf_sha256": pdf_sha256,
        "template_version": template_version,
    }


# ---------------------------------------------------------------------------
# 单条 entry 处理（含 per_entry 状态聚合）
# ---------------------------------------------------------------------------


def _process_entry(
    entry: dict[str, Any],
    index: int,
    adapter: HisWriterAdapter,
    pdf_sha256: str,
    template_version: str,
) -> dict[str, Any]:
    """处理单条 tri_link entry，返回 per_entry[i] 记录。

    任意异常被捕获并写入 ``status='error' / failed_reason``，**不向上抛**——
    整体错误由 write_rules 在循环结束后按 error_count 决定是否抛错。
    """
    try:
        _validate_entry_shape(entry, index)
        table = assert_table_allowed(entry["his_target_table"])
        sql = _build_insert_sql(table)
        params = _build_params(entry, table, pdf_sha256, template_version)

        rowcount = adapter.execute(sql, params)
        status = "applied" if rowcount > 0 else "skipped"

        return {
            "index": index,
            "rule_code": entry["his_rule_code"],
            "clause_no": entry["clause_no"],
            "his_target_table": table,
            "status": status,
            "rowcount": int(rowcount),
        }
    except (WhitelistViolationError, FieldContractViolationError, WriteFailedError) as e:
        logger.warning(
            "idempotent_write entry error: index=%s code=%s message=%s",
            index,
            e.code,
            e.message,
        )
        record: dict[str, Any] = {
            "index": index,
            "rule_code": entry.get("his_rule_code") if isinstance(entry, dict) else None,
            "clause_no": entry.get("clause_no") if isinstance(entry, dict) else None,
            "his_target_table": (
                entry.get("his_target_table") if isinstance(entry, dict) else None
            ),
            "status": "error",
            "rowcount": 0,
            "failed_reason": e.message,
            "error_code": e.code,
            # 保留原始异常（write_rules 在「全员同型契约错误」时原样重抛）
            "_error": e,
        }
        return record


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def write_rules(
    adapter: HisWriterAdapter,
    tri_link_entries: list[dict[str, Any]],
    pdf_sha256: str,
    template_version: str,
    confirm_user: str,
) -> dict[str, Any]:
    """HIS 写库主入口。

    参数：
        adapter：:class:`HisWriterAdapter` 实例，凭据 / 超时由其内部 Config 提供。
        tri_link_entries：``build_tri_link()`` 输出的三键绑定结果列表，
            每条至少含 ``clause_no / grouper_version / his_rule_code /
            his_target_table / target_codes`` 五字段。
        pdf_sha256：当前 PDF 的 SHA-256 指纹（写库层把它落进每行元数据，
            便于 audit 链回溯到原始文件）。
        template_version：模板版本号（每行元数据列）。
        confirm_user：**已点确认**的主管工号 / 姓名；非空字符串，否则
            抛 :class:`ConfirmRequiredError`（HTTP 409）。

    返回：
        字典::

            {
                "applied_count": int,    # rowcount >= 1 的条目数
                "skipped_count": int,    # rowcount == 0 的条目数（已存在 / 重复）
                "error_count":   int,    # 任意异常的条目数
                "per_entry":     [dict], # 每条 tri_link 的处理结果
                "confirm_user":  str,
                "pdf_sha256":    str,
                "template_version": str,
            }

        ``per_entry[i]`` 至少含 ``index / rule_code / clause_no /
        his_target_table / status / rowcount``；``status == 'error'`` 时
        多带 ``failed_reason`` 与 ``error_code``。

    异常：
        :class:`ConfirmRequiredError`（CONFIRM_REQUIRED, HTTP 409）——confirm_user 空。
        :class:`FieldContractViolationError`（FIELD_CONTRACT_VIOLATION, HTTP 422）——顶层入参类型错。
        :class:`WriteFailedError`（WRITE_FAILED, HTTP 502）——任意一条 tri_link 写库失败；
            ``context`` 含 ``pdf_sha256 / per_entry`` 供 audit / web 层定位。
    """
    if not isinstance(confirm_user, str) or not confirm_user.strip():
        raise ConfirmRequiredError(
            "write_rules requires non-empty confirm_user (e.g. supervisor id/name)",
            context={"confirm_user_repr": repr(confirm_user)},
        )

    _validate_top_level(tri_link_entries, pdf_sha256, template_version)
    confirm_user = confirm_user.strip()

    per_entry: list[dict[str, Any]] = []
    applied_count = 0
    skipped_count = 0
    error_count = 0

    for index, entry in enumerate(tri_link_entries):
        record = _process_entry(
            entry, index, adapter, pdf_sha256, template_version
        )
        per_entry.append(record)
        status = record["status"]
        if status == "applied":
            applied_count += 1
        elif status == "skipped":
            skipped_count += 1
        elif status == "error":
            error_count += 1
        else:  # pragma: no cover - 防御性
            error_count += 1
            record.setdefault("failed_reason", f"unknown status {status!r}")
            record.setdefault("error_code", "APP_ERROR")

    summary: dict[str, Any] = {
        "applied_count": applied_count,
        "skipped_count": skipped_count,
        "error_count": error_count,
        "per_entry": per_entry,
        "confirm_user": confirm_user,
        "pdf_sha256": pdf_sha256,
        "template_version": template_version,
    }

    if error_count > 0:
        # 全员白名单 / 字段契约违约：原样抛出第一个原始异常（保留原始 code 与 context），
        # 同时把 per_entry 注入 context 供上层 / audit 链定位。
        if error_count == len(tri_link_entries):
            first_record = per_entry[0]
            first_error = first_record.get("_error")
            first_code = first_record.get("error_code")
            if first_error is not None and first_code in {
                "WHITELIST_VIOLATION",
                "FIELD_CONTRACT_VIOLATION",
            }:
                # 把 per_entry 与 write_rules 元数据并入原异常的 context（不覆盖原 key）。
                # 关键：per_entry 中的 ``_error`` 字段保留的是**原始异常对象**（Python
                # 引用），它一旦随 context 进入 JSON 序列化路径（如 FastAPI AppError
                # handler → JSONResponse）就会抛 ``TypeError: Object of type
                # WhitelistViolationError is not JSON serializable``。在合并到
                # context 前先做 JSON 安全的浅拷贝——逐条 dict 复制并丢弃 ``_error``
                # 键——确保上层（HTTP 响应、audit log JSONL 间接路径、CLI 错误打印）
                # 都可以安全序列化。
                per_entry_for_context: list[dict[str, Any]] = [
                    {k: v for k, v in rec.items() if k != "_error"}
                    for rec in per_entry
                ]
                merged_context: dict[str, Any] = dict(first_error.context or {})
                merged_context.update(
                    {
                        "pdf_sha256": pdf_sha256,
                        "template_version": template_version,
                        "confirm_user": confirm_user,
                        "per_entry": per_entry_for_context,
                        "all_errors_same_type": True,
                    }
                )
                # 同型异常必须 100% 一致（防御性）
                if all(
                    r.get("error_code") == first_code for r in per_entry
                ):
                    raise type(first_error)(
                        first_error.message, context=merged_context
                    )

        logger.warning(
            "idempotent_write raising: applied=%d skipped=%d error=%d pdf_sha256=%s",
            applied_count,
            skipped_count,
            error_count,
            pdf_sha256,
        )
        raise WriteFailedError(
            f"HIS write encountered {error_count} error(s) out of "
            f"{len(tri_link_entries)} entries",
            context={
                "pdf_sha256": pdf_sha256,
                "template_version": template_version,
                "confirm_user": confirm_user,
                "applied_count": applied_count,
                "skipped_count": skipped_count,
                "error_count": error_count,
                # 同上：scrub ``_error`` 以保证 JSON 序列化安全。
                "per_entry": [
                    {k: v for k, v in rec.items() if k != "_error"}
                    for rec in per_entry
                ],
            },
        )

    logger.info(
        "idempotent_write ok: applied=%d skipped=%d pdf_sha256=%s confirm_user=%s",
        applied_count,
        skipped_count,
        pdf_sha256,
        confirm_user,
    )
    return summary
