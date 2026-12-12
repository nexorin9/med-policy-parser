"""医保目录调整模板（catalog_adjustment）。

模板语义：
- 适用：医保政策文件中关于「医保目录调整」的章节（domain/dictionaries/
  医保目录调整规范.md），典型动作包含：新增药品 / 调价 / 支付限制变化 / 删除条目。
- 落地：HIS 表 ``his_policy_rule``（白名单内）；与 catalog_adjustment 配套的 grouper
  版本号同样由模板自填，避免下游 mapping 模块硬编码。
- 抽取：默认走 ``model_gateway.chat()`` 配合 Pydantic ``CatalogAdjustmentSchema`` 拿到
  结构化输出；``model_gateway=None`` 时走**确定性兜底**——按 ``page_layout.main_pages``
  找含「目录」「支付」「调整」关键词的段落，每命中一段返回一条占位 clause，保证
  离线 / 无模型环境也能返回至少 1 条契约合法 clause。
- 规则守门（template-specific）：比 BaseTemplate 的 ``assert_field_contract`` 更严：
    1. ``his_target_table`` 必须等于 ``his_policy_rule``（HIS 写库白名单约束）。
    2. ``effective_date`` 必须匹配 ``YYYY-MM-DD``（写库日期格式硬约束）。
    3. ``clause_no`` 非空（目录调整每条 clause 必须有明确条款号）。
    4. ``grouper_version`` 非空（与字典版本同步的关键字段）。
    5. ``target_codes`` 必须是非空 list（目录调整每条 clause 都带编码，如药品编码 / 项目编码），
       与 violation_negative 模板的「target_codes 可空」不同。

参考：github_ref/docling/pipeline/base_extraction_pipeline.py 的 ``_extract_data`` 抽象
（模板可替换抽取）；domain/dictionaries/医保目录调整规范.md。
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from ..errors import FieldContractViolationError, ModelSchemaMismatchError
from .base import BaseTemplate, TemplateResult, assert_field_contract


# ---------------------------------------------------------------------------
# 兜底关键词：目录调整的典型表达
# ---------------------------------------------------------------------------

_KEYWORDS: tuple[str, ...] = ("目录", "支付", "调整")

# effective_date 格式硬约束：YYYY-MM-DD（写库前必校验）
_EFFECTIVE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


# ---------------------------------------------------------------------------
# Pydantic schema：约束模型输出结构；业务层只接受 CatalogAdjustmentSchema 形态
# ---------------------------------------------------------------------------


class CatalogAdjustmentClauseSchema(BaseModel):
    """单条目录调整条款的 schema 约束。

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
    his_target_table: str = "his_policy_rule"
    pdf_sha256: str


class CatalogAdjustmentSchema(BaseModel):
    """模型响应总 schema：clauses 列表。"""

    model_config = ConfigDict(extra="forbid")

    clauses: list[CatalogAdjustmentClauseSchema]


# ---------------------------------------------------------------------------
# CatalogAdjustmentTemplate
# ---------------------------------------------------------------------------


class CatalogAdjustmentTemplate(BaseTemplate):
    """医保目录调整模板。"""

    template_id: ClassVar[str] = "catalog_adjustment"
    template_version: ClassVar[str] = "2025-v1"

    # 模板专属约束：HIS 写库白名单目标表 + grouper 版本
    EXPECTED_HIS_TARGET_TABLE: ClassVar[str] = "his_policy_rule"
    EXPECTED_GROUPER_VERSION: ClassVar[str] = "2025-v1"

    # 兜底关键词集合（保留为类属性，便于子类覆盖 / 测试调整）
    FALLBACK_KEYWORDS: ClassVar[tuple[str, ...]] = _KEYWORDS

    def extract(
        self,
        page_layout: dict[str, Any],
        model_gateway: Any | None = None,
    ) -> TemplateResult:
        """抽取目录调整条款。

        路径选择：
        - ``model_gateway`` 非 None → ``_extract_via_model``：调模型按 CatalogAdjustmentSchema
          结构化输出，逐条过 ``_enforce_template_rules`` + ``assert_field_contract``。
        - ``model_gateway`` 为 None → ``_deterministic_fallback``：按 main_pages 中含
          「目录」/「支付」/「调整」关键词的段落生成占位 clause，每条仍命中契约与模板
          守门，便于离线回归与无模型骨架跑通。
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
        """调 model_gateway.chat() 拿到 CatalogAdjustmentSchema 形态响应并校验。"""
        prompt = self._build_prompt(page_layout)
        try:
            response = model_gateway.chat(
                messages=[{"role": "user", "content": prompt}],
                response_schema=CatalogAdjustmentSchema,
            )
        except ModelSchemaMismatchError:
            # 已经是结构化错误，直接抛
            raise
        except Exception as e:  # noqa: BLE001 — 模型层异常统一包成结构化错误
            raise ModelSchemaMismatchError(
                "catalog_adjustment model call failed",
                context={"error_type": type(e).__name__, "error": str(e)},
            )

        # response 可能是 dict 或 CatalogAdjustmentSchema（已校验的）；统一转 dict
        if isinstance(response, CatalogAdjustmentSchema):
            return [c.model_dump() for c in response.clauses]
        if isinstance(response, dict):
            try:
                parsed = CatalogAdjustmentSchema.model_validate(response)
            except ValidationError as e:
                raise ModelSchemaMismatchError(
                    "catalog_adjustment model response does not match schema",
                    context={"errors": e.errors()},
                )
            return [c.model_dump() for c in parsed.clauses]
        # 其它类型（list / str 等）一律视为 schema 不匹配
        raise ModelSchemaMismatchError(
            "catalog_adjustment model response is not a dict or CatalogAdjustmentSchema",
            context={"got_type": type(response).__name__},
        )

    def _build_prompt(self, page_layout: dict[str, Any]) -> str:
        """构造模型 prompt：精简描述 PDF 版面 + 字段契约要求。"""
        main_pages = page_layout.get("main_pages", [])
        attachment_pages = page_layout.get("attachment_pages", [])
        table_regions = page_layout.get("table_regions", [])
        return (
            "请从以下医保政策 PDF 版面抽取「目录调整」条款，"
            "按 JSON 列表输出每条 clause。\n"
            f"PDF SHA256: {page_layout.get('pdf_sha256', 'unknown')}\n"
            f"正文页: {main_pages}\n"
            f"附页: {attachment_pages}\n"
            f"表区数: {len(table_regions)}\n"
            "每条 clause 必须包含: "
            "clause_no (条款编号, **非空**), effective_date (YYYY-MM-DD, **非空**), "
            "scope, target_codes (药品/项目编码列表, **非空**), "
            "grouper_version (**非空**), his_rule_code, "
            "his_target_table='his_policy_rule'。"
        )

    # ------------------------------------------------------------------
    # 内部：确定性兜底
    # ------------------------------------------------------------------

    def _deterministic_fallback(
        self,
        page_layout: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """无模型时按 main_pages 中含关键词的段落生成占位 clause（保证 ≥1 条）。

        关键词集合：``目录`` / ``支付`` / ``调整``（class 属性 ``FALLBACK_KEYWORDS``）。
        选择策略：每个 main_page 在关键词命中时算 1 条；若无 main_pages 命中，仍兜底
        1 条占位 clause（保证测试与离线骨架可跑）。
        """
        pdf_sha256 = page_layout["pdf_sha256"]
        main_pages = page_layout.get("main_pages", [])

        # 实际生产中，pdfplumber 可拿到每页的完整文本；这里用 main_pages 长度近似。
        # 兜底默认 page_layout 含 page_text 字段时优先用真实文本扫描关键词。
        page_texts = page_layout.get("page_text") or {}
        matched_pages: list[int] = []
        if page_texts:
            for page in main_pages:
                text = str(page_texts.get(page, "") or "")
                if any(kw in text for kw in self.FALLBACK_KEYWORDS):
                    matched_pages.append(page)
        elif main_pages:
            # 无 page_text：兜底按 main_pages 第一页视为命中（保证至少 1 条）
            matched_pages = [int(main_pages[0])]

        if not matched_pages:
            matched_pages = [1]

        clauses: list[dict[str, Any]] = []
        for idx, page in enumerate(matched_pages, start=1):
            clauses.append(
                self._build_fallback_clause(
                    page=page,
                    field_idx=idx,
                    pdf_sha256=pdf_sha256,
                )
            )
        return clauses

    def _build_fallback_clause(
        self,
        page: int,
        field_idx: int,
        pdf_sha256: str,
    ) -> dict[str, Any]:
        """构造一条契约合法 + 模板守门通过的占位 clause。"""
        sha8 = pdf_sha256[:8]
        return {
            "clause_no": f"catalog_adjustment_p{page}_{field_idx}",
            "effective_date": "2025-01-01",  # 兜底占位日期（写库前会再校验格式）
            "scope": "目录调整",
            "target_codes": [f"CAT_CODE_{field_idx:03d}"],
            "grouper_version": self.EXPECTED_GROUPER_VERSION,
            "his_rule_code": f"HIS_RULE_{sha8}",
            "his_target_table": self.EXPECTED_HIS_TARGET_TABLE,
            "pdf_sha256": pdf_sha256,
        }

    # ------------------------------------------------------------------
    # 内部：模板专属规则守门（比 assert_field_contract更严）
    # ------------------------------------------------------------------

    def _enforce_template_rules(self, clause: dict[str, Any]) -> None:
        """catalog_adjustment 模板的硬约束。任一不满足 → FieldContractViolationError。"""
        # 1. his_target_table 必须是 his_policy_rule
        his_target_table = clause.get("his_target_table")
        if his_target_table != self.EXPECTED_HIS_TARGET_TABLE:
            raise FieldContractViolationError(
                (
                    f"catalog_adjustment requires his_target_table="
                    f"'{self.EXPECTED_HIS_TARGET_TABLE}'"
                ),
                context={
                    "expected": self.EXPECTED_HIS_TARGET_TABLE,
                    "got": his_target_table,
                },
            )

        # 2. effective_date 必须匹配 YYYY-MM-DD 且非空
        effective_date = clause.get("effective_date", "")
        if not isinstance(effective_date, str) or not _EFFECTIVE_DATE_RE.fullmatch(
            effective_date
        ):
            raise FieldContractViolationError(
                "catalog_adjustment effective_date must match YYYY-MM-DD",
                context={"got": effective_date},
            )

        # 3. clause_no 必填且非空
        clause_no = clause.get("clause_no", "")
        if not isinstance(clause_no, str) or not clause_no.strip():
            raise FieldContractViolationError(
                "catalog_adjustment clause_no must be non-empty string",
                context={"got": clause_no},
            )

        # 4. grouper_version 必填且非空
        grouper_version = clause.get("grouper_version", "")
        if not isinstance(grouper_version, str) or not grouper_version.strip():
            raise FieldContractViolationError(
                "catalog_adjustment grouper_version must be non-empty string",
                context={"got": grouper_version},
            )

        # 5. target_codes 必须是非空 list（目录调整每条 clause 都带编码）
        target_codes = clause.get("target_codes")
        if not isinstance(target_codes, list) or len(target_codes) == 0:
            raise FieldContractViolationError(
                "catalog_adjustment requires non-empty target_codes "
                "(drug/project codes list)",
                context={"got": target_codes},
            )
