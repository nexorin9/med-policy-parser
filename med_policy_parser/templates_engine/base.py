"""三套医保政策模板的公共父类。

核心约束：
- BaseTemplate 强制字段契约：clause_no / effective_date / scope / target_codes / grouper_version /
  his_rule_code / his_target_table / pdf_sha256。缺任一关键字段抛 FieldContractViolationError。
- 切换模板不重跑 PDF 版面：extract() 接收已 layouted 的 page_layout dict，不读 PDF 字节。
- extract() 默认 ``model_gateway=None`` 时走确定性兜底，保证离线测试与无模型环境也能跑通。
- TemplateResult 用 dataclass 承载，三套具体模板按各自 schema 扩展 dict 字段（his_rule_code /
  his_target_table / grouper_version 等元数据固定保留在主字段）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ..errors import FieldContractViolationError


# ---------------------------------------------------------------------------
# 字段契约：模板抽取结果必须命中的稳定字段名集合
# ---------------------------------------------------------------------------

BASE_TEMPLATE_FIELDS: frozenset[str] = frozenset(
    {
        "clause_no",
        "effective_date",
        "scope",
        "target_codes",
        "grouper_version",
        "his_rule_code",
        "his_target_table",
        "pdf_sha256",
    }
)


@dataclass
class TemplateResult:
    """模板抽取的统一返回结构。

    ``template_id`` / ``template_version`` 由具体模板自填，便于审计与路由回放。
    ``clauses`` 是契约校验通过后的条款列表，每条 dict 都命中 BASE_TEMPLATE_FIELDS。
    ``page_layout_ref`` 仅记录版本指纹（pdf_sha256 / template_id / template_version），
    不重复存 page_layout，避免重复计算与内存浪费。
    """

    template_id: str
    template_version: str
    clauses: list[dict[str, Any]] = field(default_factory=list)
    page_layout_ref: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "template_version": self.template_version,
            "clauses": list(self.clauses),
            "page_layout_ref": dict(self.page_layout_ref),
        }


class BaseTemplate(ABC):
    """三套模板的公共抽象。

    子类必须：
        - 实现 ``extract(page_layout, model_gateway=None) -> TemplateResult``
        - 设置 class 属性 ``template_id`` / ``template_version``
        - 调用 ``assert_field_contract`` 对每条 clause 做最终校验
    """

    template_id: ClassVar[str] = "base"
    template_version: ClassVar[str] = "0.0.0"

    @abstractmethod
    def extract(
        self,
        page_layout: dict[str, Any],
        model_gateway: Any | None = None,
    ) -> TemplateResult:
        """从 page_layout 抽取条款，返回 TemplateResult。

        参数：
            page_layout: pipeline.pdf_layout.layout_pdf 的产出（main_pages /
                attachment_pages / table_regions / pdf_sha256 / summary）。
            model_gateway: 可选注入；None 时子类必须走确定性兜底，保证至少返回一条
                契约合法的 clause（用于离线回归测试）。
        """

    # ------------------------------------------------------------------
    # 共享工具方法
    # ------------------------------------------------------------------

    @staticmethod
    def page_layout_pdf_sha256(page_layout: dict[str, Any]) -> str:
        """从 page_layout 取 pdf_sha256；缺值抛 FIELD_CONTRACT_VIOLATION。"""
        sha = page_layout.get("pdf_sha256")
        if not isinstance(sha, str) or not sha:
            raise FieldContractViolationError(
                "page_layout missing pdf_sha256",
                context={"has_keys": sorted(page_layout.keys())},
            )
        return sha


def assert_field_contract(clause: dict[str, Any]) -> dict[str, Any]:
    """校验单条 clause 命中 BASE_TEMPLATE_FIELDS。

    - 缺任一关键字段抛 FieldContractViolationError，context 写明缺哪个字段
      以及 clause 当前已含字段，便于错误排查。
    - target_codes 允许为空列表（有的条款本身没有编码，如违规负面清单的场景）；
      但不允许为 None 或缺失键。
    - 返回原 clause 引用，方便链式调用。
    """
    if not isinstance(clause, dict):
        raise FieldContractViolationError(
            "clause must be a dict",
            context={"got_type": type(clause).__name__},
        )
    missing = sorted(field for field in BASE_TEMPLATE_FIELDS if field not in clause)
    if missing:
        raise FieldContractViolationError(
            f"clause missing required fields: {', '.join(missing)}",
            context={
                "missing_fields": missing,
                "present_fields": sorted(clause.keys()),
            },
        )
    # 二次细化：target_codes 不可为 None，必须是 list
    if clause.get("target_codes") is None:
        raise FieldContractViolationError(
            "clause.target_codes must not be None (use [] when no codes)",
            context={"present_fields": sorted(clause.keys())},
        )
    if clause.get("pdf_sha256") in (None, ""):
        raise FieldContractViolationError(
            "clause.pdf_sha256 must be non-empty string",
            context={"present_fields": sorted(clause.keys())},
        )
    return clause
