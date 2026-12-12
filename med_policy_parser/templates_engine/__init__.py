"""templates_engine — 医保政策模板路由与字段契约校验。

设计要点：
- BaseTemplate 抽象出公共字段契约（clause_no / effective_date / scope / target_codes /
  grouper_version / his_rule_code / his_target_table / pdf_sha256），三套具体模板各自继承。
- 切换模板不重跑 PDF 版面，page_layout 在路由层只算一次（见 pipeline.template_router）。
- 字段契约校验 fail-fast：缺关键字段直接抛 FieldContractViolationError，不静默补齐。
- model_gateway 为可选项，None 时走确定性兜底（确保不依赖模型也能返回至少一条 clause，
  便于离线回归测试与无模型环境下的端到端验证）。
"""

from __future__ import annotations

from .base import (
    BASE_TEMPLATE_FIELDS,
    BaseTemplate,
    TemplateResult,
    assert_field_contract,
)
from .catalog_adjustment import (
    CatalogAdjustmentSchema,
    CatalogAdjustmentTemplate,
)
from .settlement_field import (
    SettlementFieldSchema,
    SettlementFieldTemplate,
)
from .violation_negative import (
    ViolationNegativeSchema,
    ViolationNegativeTemplate,
)

__all__ = [
    "BaseTemplate",
    "TemplateResult",
    "BASE_TEMPLATE_FIELDS",
    "assert_field_contract",
    "SettlementFieldTemplate",
    "SettlementFieldSchema",
    "CatalogAdjustmentTemplate",
    "CatalogAdjustmentSchema",
    "ViolationNegativeTemplate",
    "ViolationNegativeSchema",
]
