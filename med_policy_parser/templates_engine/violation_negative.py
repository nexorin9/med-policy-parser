"""医保违规负面清单模板（violation_negative）。

模板语义：
- 适用：医保政策文件中关于「违规负面清单」的章节（domain/dictionaries/
  医保违规负面清单.md），条例第 38 条（一般违规）与第 40 条（骗保）。
- 落地：HIS 表 ``his_policy_rule``（白名单内）；与其它两套模板共用 his_policy_rule，
  通过 scope 区分违规类别（一般违规 / 骗保）。
- 抽取：默认走 ``model_gateway.chat()`` 配合 Pydantic ``ViolationNegativeSchema`` 拿到
  结构化输出；``model_gateway=None`` 时走**确定性兜底**——按 page_text 扫描含「第 38 条」
  /「第 40 条」关键词的段落，每命中一段返回一条占位 clause（target_codes 允许为空列表
  因为违规条款不一定绑定具体编码），保证离线 / 无模型环境也能返回至少 1 条契约合法
  clause。
- 规则守门（template-specific）：比 BaseTemplate 的 ``assert_field_contract`` 更严：
    1. ``his_target_table`` 必须等于 ``his_policy_rule``（HIS 写库白名单约束）。
    2. ``effective_date`` 必须匹配 ``YYYY-MM-DD``（写库日期格式硬约束）。
    3. ``clause_no`` 必填且必须匹配 ``r'第(38|40)条\\d?'``（条例编号硬约束）。
    4. ``scope`` 必须是 ``一般违规`` 或 ``骗保``（类别枚举约束）。
    5. ``target_codes`` 允许为空列表（违规条款不一定带编码），但不允许为 None。

参考：github_ref/docling/pipeline/base_extraction_pipeline.py 的 ``_extract_data`` 抽象
（模板可替换抽取）；domain/dictionaries/医保违规负面清单.md。
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from ..errors import FieldContractViolationError, ModelSchemaMismatchError
from .base import BaseTemplate, TemplateResult, assert_field_contract


# ---------------------------------------------------------------------------
# 兜底关键词：违规负面清单条例编号（第 38 条 / 第 40 条）
# ---------------------------------------------------------------------------

_CLAUSE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"第\s*38\s*条", "第38条"),
    (r"第\s*40\s*条", "第40条"),
)

# scope 枚举：一般违规 / 骗保
_VALID_SCOPES: frozenset[str] = frozenset({"一般违规", "骗保"})

# clause_no 硬约束：仅允许第 38 / 40 条
_CLAUSE_NO_RE = re.compile(r"^第(38|40)条\d?$")

# effective_date 格式硬约束：YYYY-MM-DD
_EFFECTIVE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


# ---------------------------------------------------------------------------
# Pydantic schema：约束模型输出结构
# ---------------------------------------------------------------------------


class ViolationNegativeClauseSchema(BaseModel):
    """单条违规负面清单条款的 schema 约束。

    字段集合与 ``BASE_TEMPLATE_FIELDS`` 对齐（8 字段：clause_no / effective_date /
    scope / target_codes / grouper_version / his_rule_code / his_target_table /
    pdf_sha256）。注意 ``target_codes`` 允许空列表（违规条款不一定绑定编码）。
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


class ViolationNegativeSchema(BaseModel):
    """模型响应总 schema：clauses 列表。"""

    model_config = ConfigDict(extra="forbid")

    clauses: list[ViolationNegativeClauseSchema]


# ---------------------------------------------------------------------------
# ViolationNegativeTemplate
# ---------------------------------------------------------------------------


class ViolationNegativeTemplate(BaseTemplate):
    """医保违规负面清单模板（第 38 / 40 条口径）。"""

    template_id: ClassVar[str] = "violation_negative"
    template_version: ClassVar[str] = "2025-v1"

    # 模板专属约束
    EXPECTED_HIS_TARGET_TABLE: ClassVar[str] = "his_policy_rule"
    EXPECTED_GROUPER_VERSION: ClassVar[str] = "2025-v1"
    CLAUSE_NO_RE: ClassVar[re.Pattern[str]] = _CLAUSE_NO_RE
    VALID_SCOPES: ClassVar[frozenset[str]] = _VALID_SCOPES

    def extract(
        self,
        page_layout: dict[str, Any],
        model_gateway: Any | None = None,
    ) -> TemplateResult:
        """抽取违规负面清单条款（第 38 / 40 条口径）。

        路径选择：
        - ``model_gateway`` 非 None → ``_extract_via_model``：调模型按 ViolationNegativeSchema
          结构化输出，逐条过 ``_enforce_template_rules`` + ``assert_field_contract``。
        - ``model_gateway`` 为 None → ``_deterministic_fallback``：按 page_text 中含
          「第 38 条」/「第 40 条」关键词的段落生成占位 clause（target_codes 允许 []），
          每条仍命中契约与模板守门。
        """
        pdf_sha256 = self.page_layout_pdf_sha256(page_layout)

        if model_gateway is not None:
            raw_clauses = self._extract_via_model(page_layout, model_gateway)
        else:
            raw_clauses = self._deterministic_fallback(page_layout)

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
        """调 model_gateway.chat() 拿到 ViolationNegativeSchema 形态响应并校验。"""
        prompt = self._build_prompt(page_layout)
        try:
            response = model_gateway.chat(
                messages=[{"role": "user", "content": prompt}],
                response_schema=ViolationNegativeSchema,
            )
        except ModelSchemaMismatchError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ModelSchemaMismatchError(
                "violation_negative model call failed",
                context={"error_type": type(e).__name__, "error": str(e)},
            )

        if isinstance(response, ViolationNegativeSchema):
            return [c.model_dump() for c in response.clauses]
        if isinstance(response, dict):
            try:
                parsed = ViolationNegativeSchema.model_validate(response)
            except ValidationError as e:
                raise ModelSchemaMismatchError(
                    "violation_negative model response does not match schema",
                    context={"errors": e.errors()},
                )
            return [c.model_dump() for c in parsed.clauses]
        raise ModelSchemaMismatchError(
            "violation_negative model response is not a dict or ViolationNegativeSchema",
            context={"got_type": type(response).__name__},
        )

    def _build_prompt(self, page_layout: dict[str, Any]) -> str:
        """构造模型 prompt：精简描述 PDF 版面 + 字段契约要求。"""
        main_pages = page_layout.get("main_pages", [])
        attachment_pages = page_layout.get("attachment_pages", [])
        table_regions = page_layout.get("table_regions", [])
        return (
            "请从以下医保政策 PDF 版面抽取「违规负面清单」条款，"
            "按 JSON 列表输出每条 clause。\n"
            f"PDF SHA256: {page_layout.get('pdf_sha256', 'unknown')}\n"
            f"正文页: {main_pages}\n"
            f"附页: {attachment_pages}\n"
            f"表区数: {len(table_regions)}\n"
            "每条 clause 必须包含: "
            "clause_no (必须匹配 '第38条' 或 '第40条' 可带 1 位数字后缀), "
            "effective_date (YYYY-MM-DD), scope (一般违规 或 骗保), "
            "target_codes (允许空列表 []), grouper_version, his_rule_code, "
            "his_target_table='his_policy_rule'。"
        )

    # ------------------------------------------------------------------
    # 内部：确定性兜底（按条例编号定位段落）
    # ------------------------------------------------------------------

    def _deterministic_fallback(
        self,
        page_layout: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """无模型时按 page_text 中含「第 38 条」/「第 40 条」关键词的段落生成占位 clause。

        选择策略：扫描 page_text，对每个 main_page 检查是否含任一关键词；
        每命中一段返回一条 clause，clause_no 标准化为「第38条」/「第40条」；
        scope 由命中关键词反推（第 38 条 → 一般违规，第 40 条 → 骗保）。
        无任何命中时仍返回 1 条占位 clause（默认第 38 条）保证骨架可跑。
        """
        pdf_sha256 = page_layout["pdf_sha256"]
        main_pages = page_layout.get("main_pages", [])
        page_texts = page_layout.get("page_text") or {}

        matched: list[tuple[int, str]] = []  # (page, normalized_clause_no)
        if page_texts:
            for page in main_pages:
                text = str(page_texts.get(page, "") or "")
                for pattern, normalized in _CLAUSE_PATTERNS:
                    if re.search(pattern, text):
                        matched.append((int(page), normalized))
        elif main_pages:
            # 无 page_text：兜底按 main_pages 第一页视为命中第 38 条
            matched = [(int(main_pages[0]), "第38条")]

        if not matched:
            matched = [(1, "第38条")]

        clauses: list[dict[str, Any]] = []
        for idx, (page, clause_no) in enumerate(matched, start=1):
            clauses.append(
                self._build_fallback_clause(
                    page=page,
                    clause_no=clause_no,
                    field_idx=idx,
                    pdf_sha256=pdf_sha256,
                )
            )
        return clauses

    def _build_fallback_clause(
        self,
        page: int,
        clause_no: str,
        field_idx: int,
        pdf_sha256: str,
    ) -> dict[str, Any]:
        """构造一条契约合法 + 模板守门通过的占位 clause。"""
        sha8 = pdf_sha256[:8]
        # scope 由 clause_no 反推
        scope = "骗保" if clause_no.startswith("第40条") else "一般违规"
        return {
            "clause_no": clause_no,
            "effective_date": "2025-01-01",
            "scope": scope,
            "target_codes": [],  # 违规负面清单允许 target_codes 为空
            "grouper_version": self.EXPECTED_GROUPER_VERSION,
            "his_rule_code": f"HIS_RULE_{sha8}",
            "his_target_table": self.EXPECTED_HIS_TARGET_TABLE,
            "pdf_sha256": pdf_sha256,
        }

    # ------------------------------------------------------------------
    # 内部：模板专属规则守门
    # ------------------------------------------------------------------

    def _enforce_template_rules(self, clause: dict[str, Any]) -> None:
        """violation_negative 模板的硬约束。任一不满足 → FieldContractViolationError。"""
        # 1. his_target_table 必须是 his_policy_rule
        his_target_table = clause.get("his_target_table")
        if his_target_table != self.EXPECTED_HIS_TARGET_TABLE:
            raise FieldContractViolationError(
                (
                    f"violation_negative requires his_target_table="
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
                "violation_negative effective_date must match YYYY-MM-DD",
                context={"got": effective_date},
            )

        # 3. clause_no 必填且必须匹配 r'第(38|40)条\d?'
        clause_no = clause.get("clause_no", "")
        if not isinstance(clause_no, str) or not self.CLAUSE_NO_RE.fullmatch(
            clause_no
        ):
            raise FieldContractViolationError(
                "violation_negative clause_no must match r'第(38|40)条\\d?'",
                context={"got": clause_no},
            )

        # 4. scope 必须是 一般违规 / 骗保
        scope = clause.get("scope", "")
        if scope not in self.VALID_SCOPES:
            raise FieldContractViolationError(
                "violation_negative scope must be one of '一般违规' or '骗保'",
                context={"got": scope, "valid": sorted(self.VALID_SCOPES)},
            )

        # 5. target_codes 必须是 list（允许空列表 []，但不允许 None）
        target_codes = clause.get("target_codes")
        if not isinstance(target_codes, list):
            raise FieldContractViolationError(
                "violation_negative target_codes must be a list (use [] when empty)",
                context={"got": target_codes},
            )
