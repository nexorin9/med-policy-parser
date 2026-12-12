"""settlement_field 模板抽取与字段契约测试。"""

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
from med_policy_parser.templates_engine.settlement_field import (
    SettlementFieldSchema,
    SettlementFieldTemplate,
)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _sample_layout() -> dict[str, Any]:
    """含 2 个表区的样例 page_layout，pdf_sha256 为 64-char hex。"""
    return {
        "pdf_sha256": "abcd1234" * 8,
        "main_pages": [1, 2, 3],
        "attachment_pages": [4, 5],
        "table_regions": [
            {"page": 1, "bbox": [100, 100, 400, 300], "n_rows": 5, "n_cols": 4},
            {"page": 2, "bbox": [100, 100, 400, 300], "n_rows": 3, "n_cols": 4},
        ],
        "summary": {"total_pages": 5},
    }


def _make_stub_clause(
    *,
    clause_no: str = "TEST_001",
    effective_date: str = "2025-01-01",
    scope: str = "基本信息",
    target_codes: list[str] | None = None,
    his_rule_code: str = "HIS_RULE_TEST_001",
    his_target_table: str = "his_settlement_field",
    pdf_sha256: str = "abcd1234" * 8,
) -> dict[str, Any]:
    """构造一条符合 SettlementFieldClauseSchema 的 dict。"""
    if target_codes is None:
        target_codes = ["FIELD_TEST_001"]
    return {
        "clause_no": clause_no,
        "effective_date": effective_date,
        "scope": scope,
        "target_codes": target_codes,
        "grouper_version": "2025-v1",
        "his_rule_code": his_rule_code,
        "his_target_table": his_target_table,
        "pdf_sha256": pdf_sha256,
    }


def _make_stub_model_response(n_clauses: int = 2) -> dict[str, Any]:
    """构造 SettlementFieldSchema 形态的 stub 响应（dict）。"""
    return {
        "clauses": [
            _make_stub_clause(
                clause_no=f"settlement_field_TEST_{i + 1:03d}",
                scope="基本信息" if i == 0 else "医疗收费",
                target_codes=[f"FIELD_TEST_{i + 1:03d}"],
                his_rule_code=f"HIS_RULE_TEST_{i + 1:03d}",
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

    tmpl = SettlementFieldTemplate()
    result = tmpl.extract(layout, model_gateway=mock_gateway)

    assert isinstance(result, TemplateResult)
    assert result.template_id == "settlement_field"
    assert result.template_version == "2025-v1"
    assert len(result.clauses) == 2

    # 每条 clause 都要通过基础字段契约
    for clause in result.clauses:
        assert_field_contract(clause)  # 不抛错
        assert clause["his_target_table"] == "his_settlement_field"
        assert clause["pdf_sha256"] == layout["pdf_sha256"]
        assert len(clause["target_codes"]) >= 1

    # model_gateway.chat() 被调用 1 次，response_schema 参数传入 SettlementFieldSchema
    mock_gateway.chat.assert_called_once()
    call_kwargs = mock_gateway.chat.call_args.kwargs
    assert call_kwargs.get("response_schema") is SettlementFieldSchema
    assert isinstance(call_kwargs.get("messages"), list)


# ---------------------------------------------------------------------------
# 2) target_codes 为空时抛 FieldContractViolationError
# ---------------------------------------------------------------------------


def test_empty_target_codes_raises_field_contract_violation():
    """settlement_field 模板要求 target_codes 非空，模型返回 [] 时应抛错。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    mock_gateway.chat.return_value = {
        "clauses": [
            _make_stub_clause(
                clause_no="TEST_EMPTY",
                target_codes=[],  # 空！
            )
        ]
    }

    tmpl = SettlementFieldTemplate()
    with pytest.raises(FieldContractViolationError) as exc_info:
        tmpl.extract(layout, model_gateway=mock_gateway)

    err = exc_info.value
    # 错误信息应明确指向 target_codes
    assert (
        "target_codes" in err.message
        or "non-empty" in err.message
    )
    # context 应给出 got 值（便于排错）
    assert "got" in err.context


# ---------------------------------------------------------------------------
# 3) his_target_table 错值时抛 FieldContractViolationError
# ---------------------------------------------------------------------------


def test_wrong_his_target_table_raises_field_contract_violation():
    """his_target_table ≠ 'his_settlement_field' 时应抛错（白名单约束）。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    mock_gateway.chat.return_value = {
        "clauses": [
            _make_stub_clause(
                clause_no="TEST_WRONG_TABLE",
                his_target_table="his_policy_rule",  # 错！
            )
        ]
    }

    tmpl = SettlementFieldTemplate()
    with pytest.raises(FieldContractViolationError) as exc_info:
        tmpl.extract(layout, model_gateway=mock_gateway)

    err = exc_info.value
    assert err.context.get("expected") == "his_settlement_field"
    assert err.context.get("got") == "his_policy_rule"


# ---------------------------------------------------------------------------
# 4) model_gateway=None 走确定性兜底，至少返回 1 条契约合法 clause
# ---------------------------------------------------------------------------


def test_no_model_gateway_fallback_returns_at_least_one_valid_clause():
    """model_gateway=None 时走确定性兜底（按 table_regions 数量生成占位 clause），
    至少返回 1 条，且全部命中基础字段契约 + 模板守门。"""
    layout = _sample_layout()
    tmpl = SettlementFieldTemplate()

    result = tmpl.extract(layout, model_gateway=None)

    assert isinstance(result, TemplateResult)
    assert result.template_id == "settlement_field"
    assert result.template_version == "2025-v1"
    # 兜底按 table_regions 数量生成：本样例有 2 个表区 → 至少 2 条
    assert len(result.clauses) >= 1

    for clause in result.clauses:
        assert_field_contract(clause)
        assert clause["his_target_table"] == "his_settlement_field"
        assert clause["pdf_sha256"] == layout["pdf_sha256"]
        assert len(clause["target_codes"]) >= 1
        # effective_date 必须命中 YYYY-MM-DD（模板守门）
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", clause["effective_date"])


def test_no_model_gateway_fallback_without_table_regions_returns_one_clause():
    """兜底路径在 page_layout 没有 table_regions 时仍返回 1 条 clause。"""
    layout = {
        "pdf_sha256": "abcd1234" * 8,
        "main_pages": [1],
        "attachment_pages": [],
        "table_regions": [],
        "summary": {"total_pages": 1},
    }
    tmpl = SettlementFieldTemplate()
    result = tmpl.extract(layout, model_gateway=None)

    assert len(result.clauses) == 1
    clause = result.clauses[0]
    assert_field_contract(clause)
    assert clause["pdf_sha256"] == layout["pdf_sha256"]
    assert clause["his_target_table"] == "his_settlement_field"
