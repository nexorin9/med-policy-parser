"""mapping/sql_preview.py 单元测试。"""

from __future__ import annotations

import sqlglot
import pytest

from med_policy_parser.errors import FieldContractViolationError
from med_policy_parser.mapping.sql_preview import (
    CONFLICT_COLUMNS,
    PLACEHOLDER_CLAUSE,
    PLACEHOLDER_SHA256,
    PLACEHOLDER_TARGET_CODE,
    PREVIEW_COLUMNS,
    PREVIEW_BANNER,
    count_statements,
    fingerprint_sql_preview,
    render_sql_preview,
    render_sql_preview_for_table,
)


# ---------------------------------------------------------------------------
# 公共 fixture
# ---------------------------------------------------------------------------


def _make_entry(
    clause_no: str = "第三十八条",
    his_rule_code: str = "HIS_RULE_abc12345",
    grouper_version: str = "CHS-DRG-2025-v1",
    his_target_table: str = "his_policy_rule",
    target_codes: list[str] | None = None,
) -> dict:
    return {
        "clause_no": clause_no,
        "his_rule_code": his_rule_code,
        "grouper_version": grouper_version,
        "his_target_table": his_target_table,
        "target_codes": target_codes if target_codes is not None else ["DRG001"],
        "pdf_sha256": "<sha256>",
    }


PDF_SHA = "a" * 64
TEMPLATE_VERSION = "2025-v1"


# ---------------------------------------------------------------------------
# a) 1 条 tri_link → 1 行 INSERT
# ---------------------------------------------------------------------------


def test_single_entry_renders_one_insert() -> None:
    entry = _make_entry()
    sql_text = render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)

    assert "INSERT INTO" in sql_text
    assert "ON CONFLICT" in sql_text
    # 恰好 1 行 INSERT（按 "INSERT INTO" 出现次数计）
    assert sql_text.count("INSERT INTO") == 1
    # 恰好 1 个 ON CONFLICT 子句
    assert sql_text.count("ON CONFLICT") == 1
    # 草稿必须含顶部 banner
    assert "med-policy-parser" in sql_text and "sql_preview.py" in sql_text


def test_banner_and_placeholders_present() -> None:
    entry = _make_entry()
    sql_text = render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)

    assert sql_text.startswith(PREVIEW_BANNER)
    # 脱敏占位
    assert PLACEHOLDER_CLAUSE in sql_text
    assert PLACEHOLDER_TARGET_CODE in sql_text
    assert PLACEHOLDER_SHA256 in sql_text
    # 真实 pdf_sha256 不应出现在草稿里
    assert PDF_SHA not in sql_text


# ---------------------------------------------------------------------------
# b) 3 条 tri_link → 3 个 ON CONFLICT
# ---------------------------------------------------------------------------


def test_three_entries_render_three_on_conflict() -> None:
    entries = [
        _make_entry(clause_no="第一条", his_rule_code="HIS_RULE_00000001"),
        _make_entry(clause_no="第二条", his_rule_code="HIS_RULE_00000002"),
        _make_entry(clause_no="第三条", his_rule_code="HIS_RULE_00000003"),
    ]
    sql_text = render_sql_preview(entries, PDF_SHA, TEMPLATE_VERSION)

    assert sql_text.count("INSERT INTO") == 3
    assert sql_text.count("ON CONFLICT") == 3
    # 三条 clause_no 都在
    for clause in ("第一条", "第二条", "第三条"):
        assert clause in sql_text


def test_three_entries_split_across_tables() -> None:
    entries = [
        _make_entry(clause_no="第一条", his_target_table="his_policy_rule"),
        _make_entry(clause_no="第二条", his_target_table="his_grouper_version"),
        _make_entry(clause_no="第三条", his_target_table="his_settlement_field"),
    ]
    grouped = render_sql_preview_for_table(entries, PDF_SHA, TEMPLATE_VERSION)
    assert set(grouped.keys()) == {
        "his_policy_rule",
        "his_grouper_version",
        "his_settlement_field",
    }
    # 三个 INSERT 总数仍为 3
    total = sum(s.count("INSERT INTO") for s in grouped.values())
    assert total == 3


# ---------------------------------------------------------------------------
# c) 含特殊字符（单引号）的 clause_no 正确转义
# ---------------------------------------------------------------------------


def test_clause_no_with_single_quote_escaped() -> None:
    """clause_no 含单引号（如 O'Brien / 第'X'条）时，sqlglot 必须双向转义。"""
    entry = _make_entry(clause_no="Article O'Brien")
    sql_text = render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)

    # 关键：原始单引号必须**成对出现**（转义成两个单引号），不能裸单引号收尾字符串。
    # 实际渲染后：'Article O''Brien'（一个开头 + 两个内部 + 一个收尾 = 4 个单引号）
    assert "'Article O''Brien'" in sql_text
    # 渲染结果仍可被 sqlglot.parse 正确解析（d 用例的更严版本）
    parsed = sqlglot.parse(sql_text, dialect="postgres")
    assert any(stmt is not None for stmt in parsed)


def test_clause_no_with_chinese_quotes_safe() -> None:
    """含中文 / 全角引号的 clause_no 同样应当被原样保留并安全解析。"""
    clause = "第三十八条之一（含'补充'说明）"
    entry = _make_entry(clause_no=clause)
    sql_text = render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)

    # 中文原文（单引号会双双转义）
    expected = f"'{clause.replace(chr(39), chr(39) * 2)}'"
    assert expected in sql_text
    parsed = sqlglot.parse(sql_text, dialect="postgres")
    assert any(stmt is not None for stmt in parsed)


# ---------------------------------------------------------------------------
# d) 渲染结果用 sqlglot.parse() 验证可解析
# ---------------------------------------------------------------------------


def test_sqlglot_parse_validates_output() -> None:
    entries = [
        _make_entry(clause_no="第一条"),
        _make_entry(clause_no="第二条", his_target_table="his_settlement_field"),
    ]
    sql_text = render_sql_preview(entries, PDF_SHA, TEMPLATE_VERSION)

    parsed = sqlglot.parse(sql_text, dialect="postgres")
    # 至少解析出 2 条 INSERT
    inserts = [s for s in parsed if isinstance(s, sqlglot.exp.Insert)]
    assert len(inserts) == 2
    for stmt in inserts:
        assert isinstance(stmt.this, sqlglot.exp.Schema)
        # ON CONFLICT 子句存在
        assert stmt.args.get("conflict") is not None


def test_count_statements_matches_inserts() -> None:
    entries = [_make_entry(clause_no=f"第{idx}条") for idx in range(1, 6)]
    sql_text = render_sql_preview(entries, PDF_SHA, TEMPLATE_VERSION)
    assert count_statements(sql_text) == 5
    assert sql_text.count("INSERT INTO") == 5


def test_fingerprint_stable_across_reruns() -> None:
    entry = _make_entry()
    text1 = render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)
    text2 = render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)
    assert fingerprint_sql_preview(text1) == fingerprint_sql_preview(text2)
    # 与纯文本长度无关，应当是 64 位 SHA-256
    assert len(fingerprint_sql_preview(text1)) == 64


# ---------------------------------------------------------------------------
# 边界 / 异常
# ---------------------------------------------------------------------------


def test_empty_entries_returns_banner_only() -> None:
    text = render_sql_preview([], PDF_SHA, TEMPLATE_VERSION)
    assert PREVIEW_BANNER.splitlines()[0] in text
    assert "no tri_link entries" in text
    assert "INSERT INTO" not in text


@pytest.mark.parametrize(
    "bad_entries",
    [None, "not-a-list", 123],
)
def test_invalid_top_level_raises(bad_entries) -> None:
    with pytest.raises(FieldContractViolationError):
        render_sql_preview(bad_entries, PDF_SHA, TEMPLATE_VERSION)  # type: ignore[arg-type]


def test_empty_pdf_sha256_raises() -> None:
    with pytest.raises(FieldContractViolationError):
        render_sql_preview([_make_entry()], "", TEMPLATE_VERSION)


def test_empty_template_version_raises() -> None:
    with pytest.raises(FieldContractViolationError):
        render_sql_preview([_make_entry()], PDF_SHA, "")


def test_entry_with_unknown_his_table_raises() -> None:
    entry = _make_entry(his_target_table="his_pii_table")
    with pytest.raises(FieldContractViolationError):
        render_sql_preview([entry], PDF_SHA, TEMPLATE_VERSION)


def test_entry_missing_required_field_raises() -> None:
    bad = {
        "clause_no": "第一条",
        "his_rule_code": "HIS_RULE_x",
        "grouper_version": "CHS-DRG-2025-v1",
        # his_target_table 故意缺
        "target_codes": ["DRG001"],
    }
    with pytest.raises(FieldContractViolationError):
        render_sql_preview([bad], PDF_SHA, TEMPLATE_VERSION)  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# 常量语义锁定（防回归）
# ---------------------------------------------------------------------------


def test_preview_columns_and_conflict_columns() -> None:
    assert "rule_code" in PREVIEW_COLUMNS
    assert "clause_no" in PREVIEW_COLUMNS
    assert CONFLICT_COLUMNS == ("rule_code", "clause_no")
