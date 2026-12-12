"""结算清单字段模板（settlement_field）。

模板语义：
- 适用：医保政策文件中关于「医保结算清单字段规范」的章节（domain/dictionaries/
  医保结算清单字段规范.md），共 193 项字段分 4 个分区（基本信息 31 / 门诊慢特病 6 /
  住院诊疗 58 / 医疗收费 98）。
- 落地：HIS 表 ``his_settlement_field``（白名单内）；业务状态生命周期见 state_machine。
- 抽取：默认走 ``model_gateway.chat()`` 配合 Pydantic ``SettlementFieldSchema`` 拿到结构化
  输出；``model_gateway=None`` 时走**确定性兜底**——按 ``page_layout.table_regions`` 数量
  生成占位 clause（每个表区对应一个分区），保证离线/无模型环境也能返回至少 1 条契约
  合法 clause，便于回归测试与端到端骨架跑通。
- 规则守门（template-specific）：比 BaseTemplate 的 ``assert_field_contract`` 更严：
    1. ``his_target_table`` 必须等于 ``his_settlement_field``（HIS 写库白名单约束）。
    2. ``effective_date`` 必须匹配 ``YYYY-MM-DD``（写库日期格式硬约束）。
    3. ``target_codes`` 必须**非空**（结算清单字段模板每条 clause 必须带字段编码；
       这与违规负面清单模板的「target_codes 可空」不同，详见 violation_negative）。

参考：github_ref/docling/pipeline/base_extraction_pipeline.py 的 ``_extract_data`` 抽象
（模板可替换抽取）；domain/dictionaries/医保结算清单字段规范.md（4 个分区元数据）。
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from ..errors import FieldContractViolationError, ModelSchemaMismatchError
from .base import BaseTemplate, TemplateResult, assert_field_contract


# ---------------------------------------------------------------------------
# 4 个分区的占位元数据（用于确定性兜底；真实分区字段数与名称来自 domain 字典）
# ---------------------------------------------------------------------------

_PARTITIONS: tuple[tuple[str, str], ...] = (
    ("basic_info", "基本信息"),
    ("outpatient_chronic_special", "门诊慢特病"),
    ("inpatient_diagnosis_treatment", "住院诊疗"),
    ("medical_charges", "医疗收费"),
)

# effective_date 格式硬约束：YYYY-MM-DD（写库前必校验）
_EFFECTIVE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


# ---------------------------------------------------------------------------
# Pydantic schema：约束模型输出结构；业务层只接受 SettlementFieldSchema 形态
# ---------------------------------------------------------------------------


class SettlementFieldClauseSchema(BaseModel):
    """单条结算清单字段条款的 schema 约束。

    字段集合与 ``BASE_TEMPLATE_FIELDS`` 对齐（8 字段：clause_no / effective_date /
    scope / target_codes / grouper_version / his_rule_code / his_target_table /
    pdf_sha256），便于模型直接输出与 BaseTemplate 契约共用。
    """

    model_config = ConfigDict(extra="forbid")

    clause_no: str
    effective_date: str
    scope: str
    target_codes: list[str]
    grouper_version: str
    his_rule_code: str
    his_target_table: str = "his_settlement_field"
    pdf_sha256: str


class SettlementFieldSchema(BaseModel):
    """模型响应总 schema：clauses 列表。"""

    model_config = ConfigDict(extra="forbid")

    clauses: list[SettlementFieldClauseSchema]


# ---------------------------------------------------------------------------
# SettlementFieldTemplate
# ---------------------------------------------------------------------------


class SettlementFieldTemplate(BaseTemplate):
    """结算清单字段模板（193 项字段分区口径）。"""

    template_id: ClassVar[str] = "settlement_field"
    template_version: ClassVar[str] = "2025-v1"

    # 模板专属约束：HIS 写库白名单目标表 + grouper 版本
    EXPECTED_HIS_TARGET_TABLE: ClassVar[str] = "his_settlement_field"
    EXPECTED_GROUPER_VERSION: ClassVar[str] = "2025-v1"

    def extract(
        self,
        page_layout: dict[str, Any],
        model_gateway: Any | None = None,
    ) -> TemplateResult:
        """抽取结算清单字段条款。

        路径选择：
        - ``model_gateway`` 非 None → ``_extract_via_model``：调模型按 SettlementFieldSchema
          结构化输出，逐条过 ``_enforce_template_rules`` + ``assert_field_contract``。
        - ``model_gateway`` 为 None → ``_deterministic_fallback``：按 ``table_regions``
          数量生成占位 clause，每条仍命中契约与模板守门，便于离线回归。
        """
        pdf_sha256 = self.page_layout_pdf_sha256(page_layout)

        if model_gateway is not None:
            raw_clauses = self._extract_via_model(page_layout, model_gateway)
        else:
            raw_clauses = self._deterministic_fallback(page_layout)

        # 先 assert_field_contract（8 字段齐备），再 _enforce_template_rules（值约束）。
        # 顺序保证：缺字段时报错清晰，不会被值约束遮蔽。
        validated: list[dict[str, Any]] = []
        for clause in raw_clauses:
            assert_field_contract(clause)
            self._enforce_template_rules(clause)
            validated.append(clause)

        return TemplateResult(
            template_id=self.template_id,
            template_version=self.template_version,
            clauses=validated,
            page_layout_ref={"pdf_sha256": pdf_sha256},
        )

    # ------------------------------------------------------------------
    # 内部：模型路径
    # ------------------------------------------------------------------

    def _extract_via_model(
        self,
        page_layout: dict[str, Any],
        model_gateway: Any,
    ) -> list[dict[str, Any]]:
        """调 model_gateway.chat() 拿到 SettlementFieldSchema 形态响应并校验。"""
        prompt = self._build_prompt(page_layout)
        try:
            response = model_gateway.chat(
                messages=[{"role": "user", "content": prompt}],
                response_schema=SettlementFieldSchema,
            )
        except ModelSchemaMismatchError:
            # 已经是结构化错误，直接抛
            raise
        except Exception as e:  # noqa: BLE001 — 模型层异常统一包成结构化错误
            raise ModelSchemaMismatchError(
                "settlement_field model call failed",
                context={"error_type": type(e).__name__, "error": str(e)},
            )

        # response 可能是 dict 或 SettlementFieldSchema（已校验的）；统一转 dict
        if isinstance(response, SettlementFieldSchema):
            return [c.model_dump() for c in response.clauses]
        if isinstance(response, dict):
            try:
                parsed = SettlementFieldSchema.model_validate(response)
            except ValidationError as e:
                raise ModelSchemaMismatchError(
                    "settlement_field model response does not match schema",
                    context={"errors": e.errors()},
                )
            return [c.model_dump() for c in parsed.clauses]
        # 其它类型（list / str 等）一律视为 schema 不匹配
        raise ModelSchemaMismatchError(
            "settlement_field model response is not a dict or SettlementFieldSchema",
            context={"got_type": type(response).__name__},
        )

    def _build_prompt(self, page_layout: dict[str, Any]) -> str:
        """构造模型 prompt：精简描述 PDF 版面 + 字段契约要求。"""
        main_pages = page_layout.get("main_pages", [])
        attachment_pages = page_layout.get("attachment_pages", [])
        table_regions = page_layout.get("table_regions", [])
        return (
            "请从以下医保政策 PDF 版面抽取「结算清单字段」条款，"
            "按 JSON 列表输出每条 clause。\n"
            f"PDF SHA256: {page_layout.get('pdf_sha256', 'unknown')}\n"
            f"正文页: {main_pages}\n"
            f"附页: {attachment_pages}\n"
            f"表区数: {len(table_regions)}\n"
            "每条 clause 必须包含: "
            "clause_no, effective_date (YYYY-MM-DD), scope, "
            "target_codes (字段编码列表, **非空**), grouper_version, his_rule_code, "
            "his_target_table='his_settlement_field'。"
        )

    # ------------------------------------------------------------------
    # 内部：确定性兜底
    # ------------------------------------------------------------------

    def _deterministic_fallback(
        self,
        page_layout: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """无模型时按 table_regions 数量生成占位 clause（保证 ≥1 条）。

        选择策略：每个表区对应一个分区（按 _PARTITIONS 循环），分区名用作 scope
        与 clause_no 前缀；字段编码 target_codes 用 ``FIELD_<PARTITION>_<idx>``
        占位（**非空**，命中 settlement_field 模板的硬约束）。
        """
        pdf_sha256 = page_layout["pdf_sha256"]
        table_regions = page_layout.get("table_regions", [])

        if not table_regions:
            # 兜底：无表区时仍返回 1 条（用第 1 个分区），保证测试与离线骨架可跑
            return [
                self._build_fallback_clause(
                    partition_idx=0,
                    field_idx=1,
                    pdf_sha256=pdf_sha256,
                    page=1,
                )
            ]

        clauses: list[dict[str, Any]] = []
        for i, region in enumerate(table_regions):
            clauses.append(
                self._build_fallback_clause(
                    partition_idx=i,
                    field_idx=1,
                    pdf_sha256=pdf_sha256,
                    page=int(region.get("page", 1)),
                )
            )
        return clauses

    def _build_fallback_clause(
        self,
        partition_idx: int,
        field_idx: int,
        pdf_sha256: str,
        page: int,
    ) -> dict[str, Any]:
        """构造一条契约合法 + 模板守门通过的占位 clause。"""
        partition_short, partition_name = _PARTITIONS[
            partition_idx % len(_PARTITIONS)
        ]
        sha8 = pdf_sha256[:8]
        return {
            "clause_no": f"settlement_field_{partition_short}_p{page}_{field_idx}",
            "effective_date": "2025-01-01",  # 兜底占位日期（写库前会再校验格式）
            "scope": partition_name,
            "target_codes": [f"FIELD_{partition_short.upper()}_{field_idx:03d}"],
            "grouper_version": self.EXPECTED_GROUPER_VERSION,
            "his_rule_code": f"HIS_RULE_{sha8}",
            "his_target_table": self.EXPECTED_HIS_TARGET_TABLE,
            "pdf_sha256": pdf_sha256,
        }

    # ------------------------------------------------------------------
    # 内部：模板专属规则守门（比 assert_field_contract 更严）
    # ------------------------------------------------------------------

    def _enforce_template_rules(self, clause: dict[str, Any]) -> None:
        """settlement_field 模板的硬约束。任一不满足 → FieldContractViolationError。"""
        # 1. his_target_table 必须是 his_settlement_field
        his_target_table = clause.get("his_target_table")
        if his_target_table != self.EXPECTED_HIS_TARGET_TABLE:
            raise FieldContractViolationError(
                (
                    f"settlement_field requires his_target_table="
                    f"'{self.EXPECTED_HIS_TARGET_TABLE}'"
                ),
                context={
                    "expected": self.EXPECTED_HIS_TARGET_TABLE,
                    "got": his_target_table,
                },
            )

        # 2. effective_date 必须匹配 YYYY-MM-DD
        effective_date = clause.get("effective_date", "")
        if not isinstance(effective_date, str) or not _EFFECTIVE_DATE_RE.fullmatch(
            effective_date
        ):
            raise FieldContractViolationError(
                "settlement_field effective_date must match YYYY-MM-DD",
                context={"got": effective_date},
            )

        # 3. target_codes 必须是非空 list（结算清单字段每条 clause 都带字段编码）
        target_codes = clause.get("target_codes")
        if not isinstance(target_codes, list) or len(target_codes) == 0:
            raise FieldContractViolationError(
                "settlement_field requires non-empty target_codes "
                "(field codes list; use violation_negative for clauses without codes)",
                context={"got": target_codes},
            )
