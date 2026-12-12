"""BaseTemplate 字段契约校验与抽象约束测试。"""

from __future__ import annotations

from typing import Any

import pytest

from med_policy_parser.errors import FieldContractViolationError
from med_policy_parser.templates_engine import (
    BASE_TEMPLATE_FIELDS,
    BaseTemplate,
    TemplateResult,
    assert_field_contract,
)


# ---------------------------------------------------------------------------
# 测试用具体模板：满足最小可实例化条件，专门用于测 BaseTemplate 抽象约束
# ---------------------------------------------------------------------------


class _ConcreteTemplate(BaseTemplate):
    """用于测试的最简具体模板。"""

    template_id = "concrete_test"
    template_version = "test-v1"

    def extract(
        self,
        page_layout: dict[str, Any],
        model_gateway: Any | None = None,
    ) -> TemplateResult:
        # 用确定性兜底：返回一条契约合法的 clause
        sha = self.page_layout_pdf_sha256(page_layout)
        clause = {
            "clause_no": "TEST-001",
            "effective_date": "2025-01-01",
            "scope": "test",
            "target_codes": [],
            "grouper_version": "TEST-v1",
            "his_rule_code": "HIS_RULE_TEST",
            "his_target_table": "his_policy_rule",
            "pdf_sha256": sha,
        }
        assert_field_contract(clause)
        return TemplateResult(
            template_id=self.template_id,
            template_version=self.template_version,
            clauses=[clause],
            page_layout_ref={"pdf_sha256": sha},
        )


class _StillAbstract(BaseTemplate):
    """故意不实现 extract，应无法实例化。"""

    template_id = "still_abstract"
    template_version = "test-v1"

    # 不覆写 extract —— 验证 BaseTemplate 的抽象约束


def _sample_layout() -> dict[str, Any]:
    return {
        "pdf_sha256": "deadbeef" * 8,
        "main_pages": [1, 2, 3],
        "attachment_pages": [4, 5],
        "table_regions": [],
        "summary": {"total_pages": 5},
    }


# ---------------------------------------------------------------------------
# 1) BASE_TEMPLATE_FIELDS 完整性
# ---------------------------------------------------------------------------


def test_base_template_fields_is_frozen_and_complete():
    assert "clause_no" in BASE_TEMPLATE_FIELDS
    assert "effective_date" in BASE_TEMPLATE_FIELDS
    assert "scope" in BASE_TEMPLATE_FIELDS
    assert "target_codes" in BASE_TEMPLATE_FIELDS
    assert "grouper_version" in BASE_TEMPLATE_FIELDS
    assert "his_rule_code" in BASE_TEMPLATE_FIELDS
    assert "his_target_table" in BASE_TEMPLATE_FIELDS
    assert "pdf_sha256" in BASE_TEMPLATE_FIELDS
    # frozenset 不能 mutate
    with pytest.raises((AttributeError, TypeError)):
        BASE_TEMPLATE_FIELDS.add("extra_field")  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 2) assert_field_contract：缺 clause_no / target_codes / pdf_sha256 抛错
# ---------------------------------------------------------------------------


def test_missing_clause_no_raises():
    clause = {
        "effective_date": "2025-01-01",
        "scope": "x",
        "target_codes": [],
        "grouper_version": "v1",
        "his_rule_code": "HIS_RULE_x",
        "his_target_table": "his_policy_rule",
        "pdf_sha256": "abc",
    }
    with pytest.raises(FieldContractViolationError) as exc:
        assert_field_contract(clause)
    assert exc.value.code == "FIELD_CONTRACT_VIOLATION"
    assert "clause_no" in exc.value.context["missing_fields"]


def test_missing_target_codes_raises():
    clause = {
        "clause_no": "T-1",
        "effective_date": "2025-01-01",
        "scope": "x",
        # 缺 target_codes
        "grouper_version": "v1",
        "his_rule_code": "HIS_RULE_x",
        "his_target_table": "his_policy_rule",
        "pdf_sha256": "abc",
    }
    with pytest.raises(FieldContractViolationError) as exc:
        assert_field_contract(clause)
    assert "target_codes" in exc.value.context["missing_fields"]


def test_target_codes_none_raises():
    """target_codes 缺失键 OK 但为 None 不行；显式 None 仍抛错。"""
    clause = {
        "clause_no": "T-1",
        "effective_date": "2025-01-01",
        "scope": "x",
        "target_codes": None,  # 显式 None
        "grouper_version": "v1",
        "his_rule_code": "HIS_RULE_x",
        "his_target_table": "his_policy_rule",
        "pdf_sha256": "abc",
    }
    with pytest.raises(FieldContractViolationError) as exc:
        assert_field_contract(clause)
    assert "must not be None" in exc.value.message


def test_missing_pdf_sha256_raises():
    clause = {
        "clause_no": "T-1",
        "effective_date": "2025-01-01",
        "scope": "x",
        "target_codes": [],
        "grouper_version": "v1",
        "his_rule_code": "HIS_RULE_x",
        "his_target_table": "his_policy_rule",
        # 缺 pdf_sha256
    }
    with pytest.raises(FieldContractViolationError) as exc:
        assert_field_contract(clause)
    assert "pdf_sha256" in exc.value.context["missing_fields"]


def test_empty_pdf_sha256_raises():
    clause = {
        "clause_no": "T-1",
        "effective_date": "2025-01-01",
        "scope": "x",
        "target_codes": [],
        "grouper_version": "v1",
        "his_rule_code": "HIS_RULE_x",
        "his_target_table": "his_policy_rule",
        "pdf_sha256": "",
    }
    with pytest.raises(FieldContractViolationError):
        assert_field_contract(clause)


def test_full_clause_passes():
    clause = {
        "clause_no": "T-1",
        "effective_date": "2025-01-01",
        "scope": "x",
        "target_codes": ["DRG-A001", "DIP-B002"],
        "grouper_version": "v1",
        "his_rule_code": "HIS_RULE_x",
        "his_target_table": "his_policy_rule",
        "pdf_sha256": "abc",
    }
    out = assert_field_contract(clause)
    assert out is clause  # 返回原引用，便于链式调用


def test_non_dict_clause_raises():
    with pytest.raises(FieldContractViolationError):
        assert_field_contract("not a dict")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3) extract() 必须被具体子类实现（BaseTemplate 不能直接实例化）
# ---------------------------------------------------------------------------


def test_base_template_cannot_be_instantiated_directly():
    with pytest.raises(TypeError):
        BaseTemplate()  # type: ignore[abstract]


def test_subclass_without_extract_cannot_be_instantiated():
    with pytest.raises(TypeError):
        _StillAbstract()


def test_concrete_template_can_be_instantiated_and_extract():
    tmpl = _ConcreteTemplate()
    layout = _sample_layout()
    result = tmpl.extract(layout)
    assert isinstance(result, TemplateResult)
    assert result.template_id == "concrete_test"
    assert result.template_version == "test-v1"
    assert len(result.clauses) == 1
    clause = result.clauses[0]
    assert clause["pdf_sha256"] == layout["pdf_sha256"]
    assert_field_contract(clause)  # 不抛错


def test_extract_missing_pdf_sha256_in_page_layout_raises():
    tmpl = _ConcreteTemplate()
    bad_layout = {"main_pages": [], "attachment_pages": [], "table_regions": []}
    with pytest.raises(FieldContractViolationError):
        tmpl.extract(bad_layout)


# ---------------------------------------------------------------------------
# 4) TemplateResult.to_dict 序列化
# ---------------------------------------------------------------------------


def test_template_result_to_dict_roundtrip():
    result = TemplateResult(
        template_id="x",
        template_version="v1",
        clauses=[{"clause_no": "T-1", "pdf_sha256": "abc"}],
        page_layout_ref={"pdf_sha256": "abc"},
    )
    d = result.to_dict()
    assert d["template_id"] == "x"
    assert d["template_version"] == "v1"
    assert d["clauses"] == [{"clause_no": "T-1", "pdf_sha256": "abc"}]
    assert d["page_layout_ref"] == {"pdf_sha256": "abc"}
