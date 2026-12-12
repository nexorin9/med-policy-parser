"""条款 ↔ 病组 ↔ HIS 规则三键绑定。

每条 ``extracted_clauses[i]`` 必须命中 ``BASE_TEMPLATE_FIELDS``（来自
``templates_engine.base``）——本模块不做字段契约校验，由调用方在模板层保证。

绑定结果（每条 ``tri_link`` dict）的字段集：

    clause_no           # 来自输入
    grouper_version     # resolve_grouper() 输出
    his_rule_code       # 'HIS_RULE_' + sha256(clause_no + pdf_sha256)[:8]
    his_target_table    # 来自输入（his_settlement_field / his_policy_rule / his_grouper_version）
    target_codes        # 来自输入（已 normalize 的形式）
    pdf_sha256          # 来自入参，回填便于审计链对账

HIS 规则码格式：
    ``HIS_RULE_<sha8>``，其中 sha8 是 sha256(clause_no + pdf_sha256) 十六进制前 8 位
    （小写）。同一 clause_no + pdf_sha256 两次调用结果必相等，跨进程稳定。
"""

from __future__ import annotations

import hashlib
from typing import Any

from ..errors import FieldContractViolationError
from .grouper_resolver import resolve_grouper


# ---------------------------------------------------------------------------
# 公开常量
# ---------------------------------------------------------------------------

HIS_RULE_CODE_PREFIX: str = "HIS_RULE_"
HIS_RULE_CODE_HASH_LEN: int = 8

# 公开常量：合法的 his_target_table 集合——his_writer.whitelist 是单一真源，
# 这里只暴露白名单内子集便于测试断言，不替代 assert_table_allowed() 的运行时校验。
LEGAL_HIS_TARGET_TABLES: frozenset[str] = frozenset(
    {"his_policy_rule", "his_grouper_version", "his_settlement_field"}
)


# ---------------------------------------------------------------------------
# HIS 规则码生成
# ---------------------------------------------------------------------------


def compute_his_rule_code(clause_no: str, pdf_sha256: str) -> str:
    """生成 ``HIS_RULE_<sha8>`` 形式的稳定规则码。

    拼接规则：``clause_no + "\\x00" + pdf_sha256`` 后取 SHA-256 十六进制前 8 位。
    中间夹 ``\\x00`` 与 idempotency.compute_idempotency_key 风格一致，避免
    ``('AB','CDEF')`` 与 ``('A','BCDEF')`` 这类边界碰撞。

    入参校验：
        - clause_no 必须非空 str；
        - pdf_sha256 必须非空 str（不强制 64 字符，但实际应来自 layout_pdf）。

    异常：
        ``FieldContractViolationError``（code=FIELD_CONTRACT_VIOLATION）——入参不合法。
    """
    if not isinstance(clause_no, str) or not clause_no:
        raise FieldContractViolationError(
            "compute_his_rule_code requires non-empty clause_no",
            context={"clause_no": clause_no},
        )
    if not isinstance(pdf_sha256, str) or not pdf_sha256:
        raise FieldContractViolationError(
            "compute_his_rule_code requires non-empty pdf_sha256",
            context={"pdf_sha256": pdf_sha256},
        )
    payload = f"{clause_no}\x00{pdf_sha256}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return f"{HIS_RULE_CODE_PREFIX}{digest[:HIS_RULE_CODE_HASH_LEN]}"


# ---------------------------------------------------------------------------
# 三键绑定主入口
# ---------------------------------------------------------------------------


def _validate_inputs(
    extracted_clauses: list[dict[str, Any]],
    pdf_sha256: str,
) -> None:
    """轻量入参校验——不重复模板层的字段契约，只保证 build_tri_link 的入参形态合法。"""
    if not isinstance(extracted_clauses, list):
        raise FieldContractViolationError(
            "build_tri_link expects list[dict] for extracted_clauses",
            context={"got_type": type(extracted_clauses).__name__},
        )
    if not isinstance(pdf_sha256, str) or not pdf_sha256:
        raise FieldContractViolationError(
            "build_tri_link requires non-empty pdf_sha256",
            context={"pdf_sha256": pdf_sha256},
        )


def build_tri_link(
    extracted_clauses: list[dict[str, Any]],
    pdf_sha256: str,
) -> list[dict[str, Any]]:
    """为 extracted_clauses 列表生成三键绑定结果。

    参数：
        extracted_clauses：模板抽取阶段产出的 clause dict 列表。每条至少含
            ``clause_no`` / ``his_target_table`` / ``target_codes`` 三个字段
            （其余字段由 BASE_TEMPLATE_FIELDS 约束，由调用方保证）。
        pdf_sha256：当前 PDF 的 SHA-256 指纹（来自 pipeline.pdf_layout.layout_pdf）。

    返回：
        list[dict]，每条 dict 含 ``clause_no`` / ``grouper_version`` /
        ``his_rule_code`` / ``his_target_table`` / ``target_codes`` / ``pdf_sha256``。
        ``target_codes`` 为空列表的 clause 会被**跳过**（不生成 tri_link），
        因为这种条款本身没有编码可绑定（典型场景：违规负面清单中未限定具体编码的
        一般性条款），由 web 层在结果中按状态告知。

    异常：
        - ``FieldContractViolationError``：入参类型 / pdf_sha256 不合法；
        - ``UnknownGrouperError``：某条 clause 的 target_codes 前缀不在 DRG/DIP 白名单
          或同一 clause 混合了两类 grouper 前缀——由 ``resolve_grouper`` 抛出。
    """
    _validate_inputs(extracted_clauses, pdf_sha256)

    tri_links: list[dict[str, Any]] = []
    for index, clause in enumerate(extracted_clauses):
        if not isinstance(clause, dict):
            raise FieldContractViolationError(
                "extracted_clause must be a dict",
                context={"index": index, "got_type": type(clause).__name__},
            )
        clause_no = clause.get("clause_no")
        if not isinstance(clause_no, str) or not clause_no:
            raise FieldContractViolationError(
                "extracted_clause.clause_no must be non-empty str",
                context={"index": index, "clause_no": clause_no},
            )
        his_target_table = clause.get("his_target_table")
        if (
            not isinstance(his_target_table, str)
            or his_target_table not in LEGAL_HIS_TARGET_TABLES
        ):
            raise FieldContractViolationError(
                "extracted_clause.his_target_table must be in HIS whitelist",
                context={
                    "index": index,
                    "his_target_table": his_target_table,
                    "allowed": sorted(LEGAL_HIS_TARGET_TABLES),
                },
            )

        target_codes_raw = clause.get("target_codes")
        if target_codes_raw is None:
            raise FieldContractViolationError(
                "extracted_clause.target_codes must not be None",
                context={"index": index, "clause_no": clause_no},
            )
        # 业务约定：target_codes 为空列表的条款本身不绑定编码，跳过。
        if not isinstance(target_codes_raw, list) or len(target_codes_raw) == 0:
            continue

        # 解析 grouper——此处抛 UnknownGrouperError 由 web 层翻译为 422 + 文案。
        grouper = resolve_grouper(target_codes_raw)
        grouper_version = grouper["grouper_version"]
        normalized_codes = grouper["normalized_codes"]

        tri_links.append(
            {
                "clause_no": clause_no,
                "grouper_version": grouper_version,
                "his_rule_code": compute_his_rule_code(clause_no, pdf_sha256),
                "his_target_table": his_target_table,
                "target_codes": normalized_codes,
                "pdf_sha256": pdf_sha256,
            }
        )

    return tri_links
