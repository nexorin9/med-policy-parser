"""三键绑定模块（mapping.grouper_resolver + mapping.tri_link）测试。

覆盖维度：
1) DRG / DIP 混合条款 → 各自得到正确 grouper_version；
2) 同 clause_no + pdf_sha256 两次调用 → his_rule_code 幂等；
3) 未识别前缀 / 混合家族 → UnknownGrouperError；
4) target_codes=[] 的条款 → 不生成 tri_link；
5) 一些列外入参校验（防止运行时静默改数据）。
"""

from __future__ import annotations

import pytest

from med_policy_parser.errors import (
    FieldContractViolationError,
    UnknownGrouperError,
)
from med_policy_parser.mapping import (
    GROUPER_DIP_2025,
    GROUPER_DR_2025,
    build_tri_link,
    compute_his_rule_code,
)
from med_policy_parser.mapping.grouper_resolver import (
    SUPPORTED_GROUPER_VERSIONS,
    resolve_grouper,
)
from med_policy_parser.mapping.tri_link import (
    HIS_RULE_CODE_PREFIX,
    LEGAL_HIS_TARGET_TABLES,
)


PDF_SHA = "83265b842dc31fab9d349c1c21bc26b260bb46eff8e6a6324364e3310aef51ce"


# ---------------------------------------------------------------------------
# 工具：构造一条命中 BASE_TEMPLATE_FIELDS 的 clause dict
# ---------------------------------------------------------------------------


def _make_clause(
    clause_no: str,
    target_codes: list[str],
    his_target_table: str = "his_policy_rule",
) -> dict:
    return {
        "clause_no": clause_no,
        "effective_date": "2025-01-01",
        "scope": "测试范围",
        "target_codes": list(target_codes),
        "grouper_version": "PLACEHOLDER",  # 由 tri_link 重写
        "his_rule_code": "PLACEHOLDER",    # 由 tri_link 重写
        "his_target_table": his_target_table,
        "pdf_sha256": PDF_SHA,
    }


# ===========================================================================
# 1) grouper_resolver.resolve_grouper
# ===========================================================================


def test_resolve_grouper_drg_prefix_returns_chs_drg_2025_v1() -> None:
    result = resolve_grouper(["DRG001", "DRG002", "DRGA1.0"])
    assert result["grouper_version"] == GROUPER_DR_2025
    assert result["normalized_codes"] == ["DRG001", "DRG002", "DRGA1.0"]


def test_resolve_grouper_dip_prefix_returns_dip_2025_v1() -> None:
    result = resolve_grouper(["DIP-ICU-001", "DIP-MAIN-002"])
    assert result["grouper_version"] == GROUPER_DIP_2025
    assert result["normalized_codes"] == ["DIP-ICU-001", "DIP-MAIN-002"]


def test_resolve_grouper_normalizes_whitespace_and_case() -> None:
    result = resolve_grouper(["  drg001  ", "DRG002"])
    # 大小写归一 + 去空白 + 顺序去重
    assert result["grouper_version"] == GROUPER_DR_2025
    assert result["normalized_codes"] == ["DRG001", "DRG002"]


def test_resolve_grouper_dedupes_while_preserving_first_order() -> None:
    result = resolve_grouper(["DRG001", "DRG002", "DRG001", "DRG003"])
    assert result["normalized_codes"] == ["DRG001", "DRG002", "DRG003"]


def test_resolve_grouper_unknown_prefix_raises_unknown_grouper() -> None:
    with pytest.raises(UnknownGrouperError) as excinfo:
        resolve_grouper(["ZZZ999"])
    assert excinfo.value.code == "UNKNOWN_GROUPER"
    assert excinfo.value.context["rejected"] == ["ZZZ999"]
    assert excinfo.value.context["supported_prefixes"] == ["DRG*", "DIP*"]


def test_resolve_grouper_mixed_drg_and_dip_raises_unknown_grouper() -> None:
    with pytest.raises(UnknownGrouperError) as excinfo:
        resolve_grouper(["DRG001", "DIP-ICU-001"])
    assert excinfo.value.code == "UNKNOWN_GROUPER"
    assert excinfo.value.context["detected_versions"] == sorted(
        {GROUPER_DR_2025, GROUPER_DIP_2025}
    )


def test_resolve_grouper_empty_list_raises_unknown_grouper() -> None:
    with pytest.raises(UnknownGrouperError) as excinfo:
        resolve_grouper([])
    assert excinfo.value.code == "UNKNOWN_GROUPER"
    assert excinfo.value.context["target_codes"] == []


def test_resolve_grouper_rejects_non_list_input() -> None:
    with pytest.raises(UnknownGrouperError) as excinfo:
        resolve_grouper("DRG001")  # type: ignore[arg-type]
    assert excinfo.value.context["got_type"] == "str"


def test_supported_grouper_versions_is_frozenset_of_two() -> None:
    assert isinstance(SUPPORTED_GROUPER_VERSIONS, frozenset)
    assert SUPPORTED_GROUPER_VERSIONS == frozenset(
        {GROUPER_DR_2025, GROUPER_DIP_2025}
    )


# ===========================================================================
# 2) compute_his_rule_code
# ===========================================================================


def test_compute_his_rule_code_returns_his_rule_prefix_and_8_hex() -> None:
    code = compute_his_rule_code("第38条", PDF_SHA)
    assert code.startswith(HIS_RULE_CODE_PREFIX)
    suffix = code[len(HIS_RULE_CODE_PREFIX):]
    assert len(suffix) == 8
    assert all(ch in "0123456789abcdef" for ch in suffix)


def test_compute_his_rule_code_is_idempotent_across_calls() -> None:
    code_a = compute_his_rule_code("第38条", PDF_SHA)
    code_b = compute_his_rule_code("第38条", PDF_SHA)
    assert code_a == code_b


def test_compute_his_rule_code_differs_by_clause_no() -> None:
    a = compute_his_rule_code("第38条", PDF_SHA)
    b = compute_his_rule_code("第40条", PDF_SHA)
    assert a != b


def test_compute_his_rule_code_differs_by_pdf_sha256() -> None:
    other_sha = "0" * 64
    a = compute_his_rule_code("第38条", PDF_SHA)
    b = compute_his_rule_code("第38条", other_sha)
    assert a != b


def test_compute_his_rule_code_rejects_empty_clause_no() -> None:
    with pytest.raises(FieldContractViolationError) as excinfo:
        compute_his_rule_code("", PDF_SHA)
    assert excinfo.value.context["clause_no"] == ""


def test_compute_his_rule_code_rejects_empty_pdf_sha256() -> None:
    with pytest.raises(FieldContractViolationError) as excinfo:
        compute_his_rule_code("第38条", "")
    assert excinfo.value.context["pdf_sha256"] == ""


# ===========================================================================
# 3) build_tri_link —— 主路径
# ===========================================================================


def test_build_tri_link_three_mixed_clauses_returns_three_entries() -> None:
    clauses = [
        _make_clause("第38条", ["DRG001", "DRG002"]),
        _make_clause("第40条", ["DIP-ICU-001"]),
        _make_clause("附录1", ["DRGA1.0", "DRGA1.1"]),
    ]
    tri = build_tri_link(clauses, PDF_SHA)
    assert len(tri) == 3

    # 顺序与输入一致，grouper_version 各自正确
    assert tri[0]["clause_no"] == "第38条"
    assert tri[0]["grouper_version"] == GROUPER_DR_2025
    assert tri[0]["his_target_table"] == "his_policy_rule"
    assert tri[0]["target_codes"] == ["DRG001", "DRG002"]

    assert tri[1]["clause_no"] == "第40条"
    assert tri[1]["grouper_version"] == GROUPER_DIP_2025
    assert tri[1]["target_codes"] == ["DIP-ICU-001"]

    assert tri[2]["clause_no"] == "附录1"
    assert tri[2]["grouper_version"] == GROUPER_DR_2025
    assert tri[2]["target_codes"] == ["DRGA1.0", "DRGA1.1"]


def test_build_tri_link_his_rule_code_is_stable_across_invocations() -> None:
    clauses = [
        _make_clause("第38条", ["DRG001"]),
        _make_clause("第40条", ["DIP-ICU-001"]),
    ]
    tri_a = build_tri_link(clauses, PDF_SHA)
    tri_b = build_tri_link(clauses, PDF_SHA)
    assert tri_a[0]["his_rule_code"] == tri_b[0]["his_rule_code"]
    assert tri_a[1]["his_rule_code"] == tri_b[1]["his_rule_code"]


def test_build_tri_link_pdf_sha256_is_propagated() -> None:
    clauses = [_make_clause("第38条", ["DRG001"])]
    tri = build_tri_link(clauses, PDF_SHA)
    assert tri[0]["pdf_sha256"] == PDF_SHA
    assert tri[0]["his_rule_code"] == compute_his_rule_code("第38条", PDF_SHA)


def test_build_tri_link_skips_clauses_with_empty_target_codes() -> None:
    clauses = [
        _make_clause("第38条-empty", []),
        _make_clause("第40条", ["DIP-ICU-001"]),
        _make_clause("附录-empty", []),
    ]
    tri = build_tri_link(clauses, PDF_SHA)
    assert [t["clause_no"] for t in tri] == ["第40条"]
    # 跳过不产生 his_rule_code
    assert all(t["his_rule_code"].startswith(HIS_RULE_CODE_PREFIX) for t in tri)


def test_build_tri_link_unknown_grouper_raises_and_propagates_context() -> None:
    clauses = [
        _make_clause("第38条", ["DRG001"]),
        _make_clause("第99条", ["ZZZ001"]),  # 触发 UNKNOWN_GROUPER
    ]
    with pytest.raises(UnknownGrouperError) as excinfo:
        build_tri_link(clauses, PDF_SHA)
    assert excinfo.value.code == "UNKNOWN_GROUPER"
    assert excinfo.value.context["rejected"] == ["ZZZ001"]


def test_build_tri_link_mixed_prefix_in_single_clause_raises() -> None:
    clauses = [_make_clause("第50条", ["DRG001", "DIP-ICU-001"])]
    with pytest.raises(UnknownGrouperError) as excinfo:
        build_tri_link(clauses, PDF_SHA)
    assert excinfo.value.context["detected_versions"] == sorted(
        {GROUPER_DR_2025, GROUPER_DIP_2025}
    )


def test_build_tri_link_wrong_his_target_table_raises_field_contract() -> None:
    clauses = [_make_clause("第38条", ["DRG001"], his_target_table="his_patient")]
    with pytest.raises(FieldContractViolationError) as excinfo:
        build_tri_link(clauses, PDF_SHA)
    assert excinfo.value.context["his_target_table"] == "his_patient"
    assert excinfo.value.context["allowed"] == sorted(LEGAL_HIS_TARGET_TABLES)


def test_build_tri_link_missing_clause_no_raises_field_contract() -> None:
    bad = _make_clause("第38条", ["DRG001"])
    bad["clause_no"] = ""
    with pytest.raises(FieldContractViolationError):
        build_tri_link([bad], PDF_SHA)


def test_build_tri_link_rejects_non_list_input() -> None:
    with pytest.raises(FieldContractViolationError) as excinfo:
        build_tri_link("not-a-list", PDF_SHA)  # type: ignore[arg-type]
    assert excinfo.value.context["got_type"] == "str"


def test_build_tri_link_rejects_empty_pdf_sha256() -> None:
    clauses = [_make_clause("第38条", ["DRG001"])]
    with pytest.raises(FieldContractViolationError) as excinfo:
        build_tri_link(clauses, "")
    assert excinfo.value.context["pdf_sha256"] == ""


def test_build_tri_link_rejects_clause_with_none_target_codes() -> None:
    bad = _make_clause("第38条", ["DRG001"])
    bad["target_codes"] = None
    with pytest.raises(FieldContractViolationError):
        build_tri_link([bad], PDF_SHA)


def test_legal_his_target_tables_is_frozenset_of_three() -> None:
    assert isinstance(LEGAL_HIS_TARGET_TABLES, frozenset)
    assert LEGAL_HIS_TARGET_TABLES == frozenset(
        {"his_policy_rule", "his_grouper_version", "his_settlement_field"}
    )
