"""模板路由：把 PDF 字节一次性版面拆解后，路由到三套医保政策模板。

设计要点：
- **layout_pdf 只算一次**：路由层先把 ``pdf_bytes`` 走 ``pipeline.pdf_layout.layout_pdf``，
  拿到 ``page_layout``（含 main_pages / attachment_pages / table_regions / pdf_sha256），
  再按 ``template_id`` 调对应 ``BaseTemplate.extract(page_layout, model_gateway)``。
  切换模板时**复用** page_layout，**不**重跑版面拆解（节省端到端耗时，也是
  docling ``BasePipeline`` 多阶段编排的简化思想：阶段间传值不重算）。
- **模板白名单**（``TEMPLATE_REGISTRY``）：``settlement_field`` /
  ``catalog_adjustment`` / ``violation_negative`` 三个 enum 值，路由时只接受
  列表内的 template_id，其它一律抛 ``UnknownTemplateError``（错误码
  ``UNKNOWN_TEMPLATE``，HTTP 400）。不提供「先路由再隐式回退到 settlement_field」
  这类会掩盖调用方误传的兜底。
- **失败语义向上透传**：模板层 ``assert_field_contract`` /
  ``_enforce_template_rules`` 抛出的 ``FieldContractViolationError``（错误码
  ``FIELD_CONTRACT_VIOLATION``）原样上抛；``ModelSchemaMismatchError`` /
  ``ModelUnreachableError`` 同样直接穿透到 web / CLI，由上层统一翻译 HTTP。
- **可注入 model_gateway**：None 时走模板自带的确定性兜底（保证离线 / 无模型
  环境下端到端骨架仍能跑通），非 None 时把模型调用注入到模板 extract()。
- **输出**：返回 ``TemplateResult.to_dict()`` 形态的 dict（template_id /
  template_version / clauses / page_layout_ref），便于 web 层直接 JSON 序列化
  与前端渲染。

参考：``github_ref/docling/pipeline/base_pipeline.py`` 的多阶段编排
（``@record_stage`` / ``_extract_data`` 抽象）——只取「上游阶段产出 dict →
下个阶段拿 dict 继续处理」的骨架；本模块不引入 docling 的 VLM / ASR / OCR
子流程（与医保 PDF 业务不符）。
"""

from __future__ import annotations

from typing import Any

from ..errors import UnknownTemplateError
from ..templates_engine import (
    BaseTemplate,
    CatalogAdjustmentTemplate,
    SettlementFieldTemplate,
    ViolationNegativeTemplate,
)
from .pdf_layout import layout_pdf


# ---------------------------------------------------------------------------
# 模板白名单（路由表）
# ---------------------------------------------------------------------------
# 关键：注册顺序与「三套模板互斥」对得上：
#   - settlement_field:  结算清单字段（193 项字段分区口径）→ his_settlement_field
#   - catalog_adjustment: 医保目录调整（药品/项目/支付限制）→ his_policy_rule
#   - violation_negative: 违规负面清单（第 38 / 40 条）       → his_policy_rule
# 任何不在此 dict 的 template_id 一律 UNKNOWN_TEMPLATE（不静默回退）。
# ---------------------------------------------------------------------------

TEMPLATE_REGISTRY: dict[str, BaseTemplate] = {
    "settlement_field": SettlementFieldTemplate(),
    "catalog_adjustment": CatalogAdjustmentTemplate(),
    "violation_negative": ViolationNegativeTemplate(),
}


def list_supported_templates() -> tuple[str, ...]:
    """返回当前路由支持的全部 template_id（按注册顺序）。供 web / CLI 暴露「可用模板」枚举。"""
    return tuple(TEMPLATE_REGISTRY.keys())


# ---------------------------------------------------------------------------
# 路由 + 抽取
# ---------------------------------------------------------------------------


def route_and_extract(
    pdf_bytes: bytes,
    template_id: str,
    model_gateway: Any | None = None,
) -> dict[str, Any]:
    """路由 + 抽取主入口。

    参数：
        pdf_bytes: 上传的 PDF 字节流。
        template_id: 模板 ID，必须是 ``TEMPLATE_REGISTRY`` 的键之一。
        model_gateway: 可选注入；None 时走模板自带确定性兜底，非 None 时由
            模板内部 ``_extract_via_model`` 调用。

    返回：
        dict 形态（``TemplateResult.to_dict()``），含 template_id /
        template_version / clauses / page_layout_ref。

    抛出：
        UnknownTemplateError: template_id 不在白名单。
        PdfTooLargeError: pdf_bytes 超过 MAX_PDF_BYTES（由 layout_pdf 透传）。
        PdfNoTextLayerError: PDF 全页无文字层（由 layout_pdf 透传）。
        FieldContractViolationError: 模板字段契约校验失败（透传 FIELD_CONTRACT_VIOLATION）。
        ModelUnreachableError / ModelSchemaMismatchError: 模型路径失败（透传）。
    """
    # 1. template_id 白名单校验（fail-fast，错误信息明确给出可用模板列表）
    if template_id not in TEMPLATE_REGISTRY:
        raise UnknownTemplateError(
            f"template_id '{template_id}' is not supported",
            context={
                "got": template_id,
                "supported": list(TEMPLATE_REGISTRY.keys()),
            },
        )

    # 2. 版面拆解：只跑一次（page_layout 在路由层是单一事实来源，模板间复用）
    page_layout = layout_pdf(pdf_bytes)

    # 3. 按 template_id 路由到具体模板做抽取
    template = TEMPLATE_REGISTRY[template_id]
    result = template.extract(page_layout, model_gateway=model_gateway)

    # 4. TemplateResult → dict（to_dict 已做浅拷贝，避免路由层引用被外部改写）
    return result.to_dict()
