"""catalog_adjustment 模板抽取与字段契约测试。"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from med_policy_parser.errors import FieldContractViolationError
from med_policy_parser.templates_engine import (
    TemplateResult,
    assert_field_contract,
)
from med_policy_parser.templates_engine.catalog_adjustment import (
    CatalogAdjustmentSchema,
    CatalogAdjustmentTemplate,
)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _sample_layout(
    *,
    pdf_sha256: str = "deadbeef" * 8,
    main_pages: list[int] | None = None,
    table_regions: list[dict[str, Any]] | None = None,
    page_text: dict[int, str] | None = None,
) -> dict[str, Any]:
    """含 2 个表区的样例 page_layout，pdf_sha256 为 64-char hex。

    默认 page_text 包含「目录」「支付」「调整」关键词（让兜底能命中 1+ 段）。
    """
    if main_pages is None:
        main_pages = [1, 2, 3]
    if table_regions is None:
        table_regions = [
            {"page": 1, "bbox": [100, 100, 400, 300], "n_rows": 5, "n_cols": 4},
            {"page": 2, "bbox": [100, 100, 400, 300], "n_rows": 3, "n_cols": 4},
        ]
    if page_text is None:
        # 默认 page 1 含「目录调整」、page 2 含「支付限制」——确保兜底 ≥1 命中
        page_text = {1: "目录调整清单", 2: "支付限制变化", 3: "其他说明"}
    return {
        "pdf_sha256": pdf_sha256,
        "main_pages": main_pages,
        "attachment_pages": [4, 5],
        "table_regions": table_regions,
        "page_text": page_text,
        "summary": {"total_pages": 5},
    }


def _make_stub_clause(
    *,
    clause_no: str = "CAT_001",
    effective_date: str = "2025-01-01",
    scope: str = "目录调整",
    target_codes: list[str] | None = None,
    grouper_version: str = "2025-v1",
    his_rule_code: str = "HIS_RULE_CAT_001",
    his_target_table: str = "his_policy_rule",
    pdf_sha256: str = "deadbeef" * 8,
) -> dict[str, Any]:
    """构造一条符合 CatalogAdjustmentClauseSchema 的 dict。"""
    if target_codes is None:
        target_codes = ["CAT_CODE_001"]
    return {
        "clause_no": clause_no,
        "effective_date": effective_date,
        "scope": scope,
        "target_codes": target_codes,
        "grouper_version": grouper_version,
        "his_rule_code": his_rule_code,
        "his_target_table": his_target_table,
        "pdf_sha256": pdf_sha256,
    }


def _make_stub_model_response(n_clauses: int = 2) -> dict[str, Any]:
    """构造 CatalogAdjustmentSchema 形态的 stub 响应（dict）。"""
    return {
        "clauses": [
            _make_stub_clause(
                clause_no=f"catalog_adjustment_TEST_{i + 1:03d}",
                scope="目录调整",
                target_codes=[f"CAT_CODE_{i + 1:03d}"],
                his_rule_code=f"HIS_RULE_CAT_{i + 1:03d}",
            )
            for i in range(n_clauses)
        ]
    }


# ---------------------------------------------------------------------------
# 1) stub model_gateway 路径：extract() 返回 TemplateResult 且 clauses 全部命中契约
# ---------------------------------------------------------------------------


def test_stub_model_gateway_returns_template_result_with_field_contract():
    """Stub 模型返回合法 schema，extract 应当返回 TemplateResult，
    每条 clause 都通过 BaseTemplate 的字段契约校验。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    mock_gateway.chat.return_value = _make_stub_model_response(2)

    tmpl = CatalogAdjustmentTemplate()
    result = tmpl.extract(layout, model_gateway=mock_gateway)

    assert isinstance(result, TemplateResult)
    assert result.template_id == "catalog_adjustment"
    assert result.template_version == "2025-v1"
    assert len(result.clauses) == 2

    # 每条 clause 都要通过基础字段契约
    for clause in result.clauses:
        assert_field_contract(clause)  # 不抛错
        assert clause["his_target_table"] == "his_policy_rule"
        assert clause["pdf_sha256"] == layout["pdf_sha256"]
        assert len(clause["target_codes"]) >= 1
        assert clause["grouper_version"]  # 非空
        assert clause["clause_no"]  # 非空

    # model_gateway.chat() 被调用 1 次，response_schema 参数传入 CatalogAdjustmentSchema
    mock_gateway.chat.assert_called_once()
    call_kwargs = mock_gateway.chat.call_args.kwargs
    assert call_kwargs.get("response_schema") is CatalogAdjustmentSchema
    assert isinstance(call_kwargs.get("messages"), list)


# ---------------------------------------------------------------------------
# 2) grouper_version 缺失时抛 FieldContractViolationError
# ---------------------------------------------------------------------------


def test_missing_grouper_version_raises_field_contract_violation():
    """catalog_adjustment 模板要求 grouper_version 非空，缺失/为空时应抛错。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    # Pydantic schema 仍接受空字符串（str 类型合法），但 _enforce_template_rules 守门拒收
    bad_clause = _make_stub_clause(clause_no="NO_GROUPER", grouper_version="")
    mock_gateway.chat.return_value = {"clauses": [bad_clause]}

    tmpl = CatalogAdjustmentTemplate()
    with pytest.raises(FieldContractViolationError) as exc_info:
        tmpl.extract(layout, model_gateway=mock_gateway)

    err = exc_info.value
    # 错误信息应明确指向 grouper_version
    assert "grouper_version" in err.message


# ---------------------------------------------------------------------------
# 3) his_target_table 错值时抛 FieldContractViolationError
# ---------------------------------------------------------------------------


def test_wrong_his_target_table_raises_field_contract_violation():
    """his_target_table ≠ 'his_policy_rule' 时应抛错（白名单约束）。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    mock_gateway.chat.return_value = {
        "clauses": [
            _make_stub_clause(
                clause_no="CAT_WRONG_TABLE",
                his_target_table="his_settlement_field",  # 错！
            )
        ]
    }

    tmpl = CatalogAdjustmentTemplate()
    with pytest.raises(FieldContractViolationError) as exc_info:
        tmpl.extract(layout, model_gateway=mock_gateway)

    err = exc_info.value
    assert err.context.get("expected") == "his_policy_rule"
    assert err.context.get("got") == "his_settlement_field"


# ---------------------------------------------------------------------------
# 4) model_gateway=None 走确定性兜底，至少返回 1 条契约合法 clause
# ---------------------------------------------------------------------------


def test_fallback_path_returns_at_least_one_clause_on_sample_pdf():
    """model_gateway=None 时走确定性兜底（按 main_pages 含「目录」/「支付」/「调整」
    关键词的段落生成占位 clause），至少返回 1 条，且全部命中基础字段契约 + 模板守门。"""
    layout = _sample_layout()
    tmpl = CatalogAdjustmentTemplate()

    result = tmpl.extract(layout, model_gateway=None)

    assert isinstance(result, TemplateResult)
    assert result.template_id == "catalog_adjustment"
    assert result.template_version == "2025-v1"
    # 兜底按 page_text 关键词命中：page 1 + page 2 都含关键词 → 至少 2 条
    assert len(result.clauses) >= 1

    for clause in result.clauses:
        assert_field_contract(clause)
        assert clause["his_target_table"] == "his_policy_rule"
        assert clause["pdf_sha256"] == layout["pdf_sha256"]
        assert len(clause["target_codes"]) >= 1
        # effective_date 必须命中 YYYY-MM-DD（模板守门）
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", clause["effective_date"])
        # grouper_version 必须非空
        assert clause["grouper_version"]
        # clause_no 必须非空
        assert clause["clause_no"]


def test_fallback_path_without_matching_keywords_returns_one_clause():
    """兜底路径在 page_text 全部不含关键词时仍返回 1 条（保证骨架可跑）。"""
    layout = _sample_layout(
        main_pages=[1],
        table_regions=[],
        page_text={1: "无关正文"},  # 不含任何兜底关键词
    )
    tmpl = CatalogAdjustmentTemplate()
    result = tmpl.extract(layout, model_gateway=None)

    # 兜底 fallback 应保证至少 1 条 clause
    assert len(result.clauses) >= 1
    clause = result.clauses[0]
    assert_field_contract(clause)
    assert clause["his_target_table"] == "his_policy_rule"
    assert clause["pdf_sha256"] == layout["pdf_sha256"]
    # 兜底 clause_no 形如 catalog_adjustment_pX_N
    assert clause["clause_no"].startswith("catalog_adjustment_p")
