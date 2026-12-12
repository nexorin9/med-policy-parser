"""violation_negative 模板抽取与字段契约测试。"""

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
from med_policy_parser.templates_engine.violation_negative import (
    ViolationNegativeSchema,
    ViolationNegativeTemplate,
)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _sample_layout(
    *,
    pdf_sha256: str = "deadbeef" * 8,
    main_pages: list[int] | None = None,
    page_text: dict[int, str] | None = None,
) -> dict[str, Any]:
    """默认 page_text 含「第 38 条」/「第 40 条」关键词，让兜底能命中 2 段。"""
    if main_pages is None:
        main_pages = [1, 2, 3]
    if page_text is None:
        # page 1 含「第 38 条」→ 一般违规
        # page 2 含「第 40 条」→ 骗保
        # page 3 不含
        page_text = {
            1: "医保违规行为按第 38 条规定处理",
            2: "骗保情形按第 40 条规定处理",
            3: "其他说明",
        }
    return {
        "pdf_sha256": pdf_sha256,
        "main_pages": main_pages,
        "attachment_pages": [4, 5],
        "table_regions": [],
        "page_text": page_text,
        "summary": {"total_pages": 5},
    }


def _make_stub_clause(
    *,
    clause_no: str = "第38条",
    effective_date: str = "2025-01-01",
    scope: str = "一般违规",
    target_codes: list[str] | None = None,
    grouper_version: str = "2025-v1",
    his_rule_code: str = "HIS_RULE_VIO_001",
    his_target_table: str = "his_policy_rule",
    pdf_sha256: str = "deadbeef" * 8,
) -> dict[str, Any]:
    """构造一条符合 ViolationNegativeClauseSchema 的 dict。"""
    if target_codes is None:
        # 违规条款不一定带编码，默认给空列表
        target_codes = []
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


def _make_stub_model_response() -> dict[str, Any]:
    """构造 ViolationNegativeSchema 形态的 stub 响应（dict）。"""
    return {
        "clauses": [
            _make_stub_clause(
                clause_no="第38条",
                scope="一般违规",
                his_rule_code="HIS_RULE_VIO_38",
            ),
            _make_stub_clause(
                clause_no="第40条",
                scope="骗保",
                his_rule_code="HIS_RULE_VIO_40",
            ),
        ]
    }


# ---------------------------------------------------------------------------
# a) stub model_gateway 路径：extract() 返回 TemplateResult 且 clauses 全部命中契约
# ---------------------------------------------------------------------------


def test_stub_model_gateway_returns_template_result_with_field_contract():
    """Stub 模型返回合法 schema，extract 应当返回 TemplateResult，
    每条 clause 都通过 BaseTemplate 的字段契约 + 模板专属守门。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    mock_gateway.chat.return_value = _make_stub_model_response()

    tmpl = ViolationNegativeTemplate()
    result = tmpl.extract(layout, model_gateway=mock_gateway)

    assert isinstance(result, TemplateResult)
    assert result.template_id == "violation_negative"
    assert result.template_version == "2025-v1"
    assert len(result.clauses) == 2

    # 每条 clause 都通过基础字段契约
    for clause in result.clauses:
        assert_field_contract(clause)  # 不抛错
        assert clause["his_target_table"] == "his_policy_rule"
        assert clause["pdf_sha256"] == layout["pdf_sha256"]
        assert isinstance(clause["target_codes"], list)  # 允许 []
        assert clause["grouper_version"]  # 非空
        assert re.match(r"^第(38|40)条\d?$", clause["clause_no"])
        assert clause["scope"] in {"一般违规", "骗保"}

    # model_gateway.chat() 被调用 1 次，response_schema 参数传入 ViolationNegativeSchema
    mock_gateway.chat.assert_called_once()
    call_kwargs = mock_gateway.chat.call_args.kwargs
    assert call_kwargs.get("response_schema") is ViolationNegativeSchema
    assert isinstance(call_kwargs.get("messages"), list)


# ---------------------------------------------------------------------------
# b) clause_no 格式错（第 38 / 40 条之外）→ FieldContractViolationError
# ---------------------------------------------------------------------------


def test_wrong_clause_no_format_raises_field_contract_violation():
    """clause_no 不匹配 r'第(38|40)条\\d?' 时应抛错。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    # clause_no 用「第 50 条」→ 不在白名单
    bad_clause = _make_stub_clause(clause_no="第50条", scope="一般违规")
    mock_gateway.chat.return_value = {"clauses": [bad_clause]}

    tmpl = ViolationNegativeTemplate()
    with pytest.raises(FieldContractViolationError) as exc_info:
        tmpl.extract(layout, model_gateway=mock_gateway)

    err = exc_info.value
    assert "clause_no" in err.message
    # 错误上下文应指出实际收到的 clause_no
    assert err.context.get("got") == "第50条"


# ---------------------------------------------------------------------------
# c) scope 错值（非「一般违规」/「骗保」）→ FieldContractViolationError
# ---------------------------------------------------------------------------


def test_wrong_scope_value_raises_field_contract_violation():
    """scope 必须是 一般违规 / 骗保 之一，否则抛 FieldContractViolationError。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    bad_clause = _make_stub_clause(
        clause_no="第38条", scope="其他"  # 错：不在枚举内
    )
    mock_gateway.chat.return_value = {"clauses": [bad_clause]}

    tmpl = ViolationNegativeTemplate()
    with pytest.raises(FieldContractViolationError) as exc_info:
        tmpl.extract(layout, model_gateway=mock_gateway)

    err = exc_info.value
    assert "scope" in err.message
    assert err.context.get("got") == "其他"
    assert "一般违规" in err.context.get("valid", [])
    assert "骗保" in err.context.get("valid", [])


# ---------------------------------------------------------------------------
# d) target_codes=[] 允许（违规条款不一定带编码）
# ---------------------------------------------------------------------------


def test_empty_target_codes_is_allowed():
    """violation_negative 与 settlement_field/catalog_adjustment 不同：
    target_codes 允许为空列表（违规条款不一定绑定具体编码），不应抛错。"""
    layout = _sample_layout()
    mock_gateway = MagicMock()
    # 显式 target_codes=[]
    clause_with_empty_codes = _make_stub_clause(
        clause_no="第38条", scope="一般违规", target_codes=[]
    )
    mock_gateway.chat.return_value = {"clauses": [clause_with_empty_codes]}

    tmpl = ViolationNegativeTemplate()
    result = tmpl.extract(layout, model_gateway=mock_gateway)

    assert len(result.clauses) == 1
    assert result.clauses[0]["target_codes"] == []
    assert_field_contract(result.clauses[0])  # 不抛错


# ---------------------------------------------------------------------------
# e) 兜底路径（model_gateway=None）按条例编号定位段落，≥1 条 clause
# ---------------------------------------------------------------------------


def test_fallback_path_returns_at_least_one_clause_by_clause_no():
    """model_gateway=None 时走确定性兜底：按 page_text 扫描「第 38 条」/「第 40 条」
    关键词定位段落，≥1 条 clause，每条命中契约 + 模板守门。"""
    layout = _sample_layout()
    tmpl = ViolationNegativeTemplate()

    result = tmpl.extract(layout, model_gateway=None)

    assert isinstance(result, TemplateResult)
    assert result.template_id == "violation_negative"
    assert result.template_version == "2025-v1"
    # 默认 page_text 同时含第 38 / 40 条 → 至少 2 条
    assert len(result.clauses) >= 1

    for clause in result.clauses:
        assert_field_contract(clause)
        assert clause["his_target_table"] == "his_policy_rule"
        assert clause["pdf_sha256"] == layout["pdf_sha256"]
        # clause_no 必须是 第38条 / 第40条 形态
        assert re.match(r"^第(38|40)条\d?$", clause["clause_no"])
        # scope 必须命中枚举
        assert clause["scope"] in {"一般违规", "骗保"}
        # target_codes 必须是 list（允许 []）
        assert isinstance(clause["target_codes"], list)
        # effective_date 必须命中 YYYY-MM-DD
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", clause["effective_date"])


def test_fallback_path_scope_inferred_from_clause_no():
    """兜底路径的 scope 由 clause_no 反推：第 38 条 → 一般违规，第 40 条 → 骗保。"""
    layout = _sample_layout(
        main_pages=[1, 2],
        page_text={1: "违规按第 38 条处理", 2: "骗保按第 40 条处理"},
    )
    tmpl = ViolationNegativeTemplate()
    result = tmpl.extract(layout, model_gateway=None)

    by_clause = {c["clause_no"]: c for c in result.clauses}
    assert "第38条" in by_clause
    assert "第40条" in by_clause
    assert by_clause["第38条"]["scope"] == "一般违规"
    assert by_clause["第40条"]["scope"] == "骗保"


def test_fallback_path_without_matching_keywords_returns_one_clause():
    """兜底路径在 page_text 全部不含「第 38 / 40 条」关键词时仍返回 1 条占位。"""
    layout = _sample_layout(
        main_pages=[1], page_text={1: "无关正文"}
    )
    tmpl = ViolationNegativeTemplate()
    result = tmpl.extract(layout, model_gateway=None)

    # 兜底 fallback 应保证至少 1 条 clause
    assert len(result.clauses) >= 1
    clause = result.clauses[0]
    assert_field_contract(clause)
    assert clause["his_target_table"] == "his_policy_rule"
    assert clause["pdf_sha256"] == layout["pdf_sha256"]
    # 默认占位为第 38 条
    assert clause["clause_no"] == "第38条"
    assert clause["scope"] == "一般违规"
