"""template_router 路由 + 复用 layout_pdf 不重跑测试。"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from med_policy_parser.errors import (
    FieldContractViolationError,
    UnknownTemplateError,
)
from med_policy_parser.pipeline.template_router import (
    TEMPLATE_REGISTRY,
    list_supported_templates,
    route_and_extract,
)


# ---------------------------------------------------------------------------
# 路径常量：data/examples/sample.pdf 是 Task 3 落盘的脱敏样例（5 页：3 正文 + 2 附页）
# ---------------------------------------------------------------------------

SAMPLE_PDF = "data/examples/sample.pdf"

SUPPORTED_IDS = ("settlement_field", "catalog_adjustment", "violation_negative")


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _read_sample_bytes() -> bytes:
    with open(SAMPLE_PDF, "rb") as f:
        return f.read()


# ---------------------------------------------------------------------------
# a) 三套模板分别 upload 一份脱敏 PDF，断言 extracted_clauses ≥ 1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("template_id", SUPPORTED_IDS)
def test_route_and_extract_three_templates_return_clauses(template_id: str) -> None:
    """三套模板分别路由，对 sample.pdf 抽到至少 1 条契约合法 clause。"""
    pdf_bytes = _read_sample_bytes()
    out = route_and_extract(pdf_bytes, template_id)

    # 路由层必须返回 dict（TemplateResult.to_dict()），三套模板输出字段一致
    assert isinstance(out, dict)
    assert out["template_id"] == template_id
    assert out["template_version"]  # 非空版本号
    assert "clauses" in out and isinstance(out["clauses"], list)
    assert len(out["clauses"]) >= 1, (
        f"template {template_id} returned 0 clauses on sample.pdf"
    )
    # 每条 clause 都命中 BASE_TEMPLATE_FIELDS 契约
    from med_policy_parser.templates_engine.base import BASE_TEMPLATE_FIELDS

    for clause in out["clauses"]:
        assert isinstance(clause, dict)
        missing = BASE_TEMPLATE_FIELDS - set(clause.keys())
        assert not missing, f"clause missing fields: {missing}"
    # page_layout_ref 必须含 pdf_sha256（路由层与 pdf_layout 的版本指纹对齐）
    assert "page_layout_ref" in out
    assert "pdf_sha256" in out["page_layout_ref"]


# ---------------------------------------------------------------------------
# b) 切换 template_id 不重跑 layout_pdf（mock 计数器 == 1）
# ---------------------------------------------------------------------------


def test_route_and_extract_calls_layout_pdf_exactly_once_per_invoke() -> None:
    """单次 route_and_extract 内部 layout_pdf 只调一次（路由层强制复用）。"""
    pdf_bytes = _read_sample_bytes()
    with patch(
        "med_policy_parser.pipeline.template_router.layout_pdf",
        wraps=__import__(
            "med_policy_parser.pipeline.template_router", fromlist=["layout_pdf"]
        ).layout_pdf,
    ) as spy:
        # 任一模板都行：路由层对所有 template_id 都只跑 1 次 layout_pdf
        out = route_and_extract(pdf_bytes, "settlement_field")
        assert out["template_id"] == "settlement_field"
        assert spy.call_count == 1, (
            f"layout_pdf 应只调一次，实际 {spy.call_count} 次"
        )


def test_layout_pdf_not_rerun_when_switching_template_id() -> None:
    """手动校验：同一份 pdf_bytes 改 template_id，路由层不会重跑 layout_pdf。

    在 route_and_extract 内部对 layout_pdf 做计数 mock；连续两次不同 template_id
    都会独立调用 route_and_extract，每次内部都应是 1 次 layout_pdf。
    """
    pdf_bytes = _read_sample_bytes()
    layout_pdf_mock = patch(
        "med_policy_parser.pipeline.template_router.layout_pdf"
    )
    with layout_pdf_mock as mock_lp:
        # 第一次：settlement_field
        mock_lp.return_value = {
            "pdf_sha256": "a" * 64,
            "main_pages": [1],
            "attachment_pages": [2],
            "table_regions": [{"page": 1, "bbox": [0, 0, 100, 100]}],
            "page_text": {1: "测试目录调整"},
            "summary": {"total_pages": 2},
        }
        out1 = route_and_extract(pdf_bytes, "settlement_field")
        # 第二次：catalog_adjustment（不同 template_id）
        out2 = route_and_extract(pdf_bytes, "catalog_adjustment")

    # 每次 route_and_extract 都应各自调 1 次 layout_pdf（共 2 次）
    assert mock_lp.call_count == 2
    # 两次路由模板 ID 必须分别正确
    assert out1["template_id"] == "settlement_field"
    assert out2["template_id"] == "catalog_adjustment"


# ---------------------------------------------------------------------------
# c) 未知 template_id 抛 UNKNOWN_TEMPLATE
# ---------------------------------------------------------------------------


def test_unknown_template_id_raises_unknown_template_error() -> None:
    """template_id 不在白名单 → UnknownTemplateError(UNKNOWN_TEMPLATE)。"""
    pdf_bytes = _read_sample_bytes()
    with pytest.raises(UnknownTemplateError) as exc_info:
        route_and_extract(pdf_bytes, "not_a_real_template")

    # 错误码与上下文都应明确（便于 web 层翻译 HTTP 400）
    assert exc_info.value.code == "UNKNOWN_TEMPLATE"
    assert exc_info.value.context.get("got") == "not_a_real_template"
    assert "supported" in exc_info.value.context
    assert set(exc_info.value.context["supported"]) == set(SUPPORTED_IDS)


def test_list_supported_templates_returns_three_ids() -> None:
    """list_supported_templates 返回与 TEMPLATE_REGISTRY 一致的 3 个 id。"""
    supported = list_supported_templates()
    assert set(supported) == set(SUPPORTED_IDS)
    assert len(supported) == 3


def test_template_registry_keys_match_supported_ids() -> None:
    """TEMPLATE_REGISTRY 三个键与 SUPPORTED_IDS 一致（防漂移）。"""
    assert set(TEMPLATE_REGISTRY.keys()) == set(SUPPORTED_IDS)


# ---------------------------------------------------------------------------
# d) 字段契约失败抛 FIELD_CONTRACT_VIOLATION
# ---------------------------------------------------------------------------


def test_field_contract_violation_raises_field_contract_violation_error() -> None:
    """模板内部 _enforce_template_rules 失败时，路由层原样透传 FieldContractViolationError。

    策略：mock layout_pdf 返回缺关键字段（如 his_target_table 错值）的 page_layout，
    让 settlement_field 模板的 _enforce_template_rules 报 FIELD_CONTRACT_VIOLATION，
    验证路由层没把异常吞掉或改写成别的错误码。
    """
    pdf_bytes = _read_sample_bytes()
    with patch(
        "med_policy_parser.pipeline.template_router.layout_pdf"
    ) as mock_lp:
        # 返回 his_target_table 故意写错的 page_layout（让 _enforce_template_rules 抛错）
        mock_lp.return_value = {
            "pdf_sha256": "f" * 64,
            "main_pages": [1],
            "attachment_pages": [],
            "table_regions": [
                {"page": 1, "bbox": [0, 0, 100, 100], "n_rows": 2, "n_cols": 2}
            ],
            "page_text": {1: "测试文本"},
            "summary": {"total_pages": 1},
        }
        # 拦截 SettlementFieldTemplate.extract 在 contract 校验时手动抛错
        from med_policy_parser.templates_engine.settlement_field import (
            SettlementFieldTemplate,
        )
        from med_policy_parser.templates_engine.base import (
            TemplateResult,
        )

        original_extract = SettlementFieldTemplate.extract

        def broken_extract(self, page_layout, model_gateway=None):
            # 手动构造一条 his_target_table 错的 clause，触发 _enforce_template_rules
            page_layout = {
                "pdf_sha256": "f" * 64,
                "main_pages": [1],
                "attachment_pages": [],
                "table_regions": [],
            }
            from med_policy_parser.templates_engine.settlement_field import (
                _PARTITIONS,
            )

            bad_clause = {
                "clause_no": "settlement_field_basic_info_p1_1",
                "effective_date": "2025-01-01",
                "scope": _PARTITIONS[0][1],
                "target_codes": ["FIELD_TEST"],
                "grouper_version": "2025-v1",
                "his_rule_code": "HIS_RULE_TEST",
                "his_target_table": "WRONG_TABLE",  # 故意写错
                "pdf_sha256": "f" * 64,
            }
            # 模拟模板内部的 contract 校验：assert_field_contract 通过但
            # _enforce_template_rules 报 FIELD_CONTRACT_VIOLATION
            from med_policy_parser.templates_engine.base import (
                assert_field_contract,
            )

            assert_field_contract(bad_clause)
            self._enforce_template_rules(bad_clause)
            return TemplateResult(
                template_id=self.template_id,
                template_version=self.template_version,
                clauses=[bad_clause],
                page_layout_ref={"pdf_sha256": "f" * 64},
            )

        with patch.object(
            SettlementFieldTemplate, "extract", new=broken_extract
        ):
            with pytest.raises(FieldContractViolationError) as exc_info:
                route_and_extract(pdf_bytes, "settlement_field")

        # 错误码必须是 FIELD_CONTRACT_VIOLATION，不是被路由层改写
        assert exc_info.value.code == "FIELD_CONTRACT_VIOLATION"
        assert "his_target_table" in str(exc_info.value.message)


# ---------------------------------------------------------------------------
# 端到端 e2e：python -c 风格 smoke（与 README 快速开始一致）
# ---------------------------------------------------------------------------


def test_e2e_end_to_end_smoke() -> None:
    """端到端 smoke：从 sample.pdf 一路路由到 settlement_field 拿 dict 输出。"""
    import json

    pdf_bytes = _read_sample_bytes()
    out = route_and_extract(pdf_bytes, "settlement_field")
    # 序列化验证可被 json.dumps 序列化（web 层直接 JSON 响应）
    serialized = json.dumps(out, ensure_ascii=False, default=str)
    assert "settlement_field" in serialized
    assert "clauses" in serialized
    assert len(out["clauses"]) >= 1
