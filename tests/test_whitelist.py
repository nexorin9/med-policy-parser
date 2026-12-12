"""``his_writer.whitelist`` 单元测试。

覆盖 6 个场景：

  a) 三个白名单表 ``his_policy_rule`` / ``his_grouper_version`` /
     ``his_settlement_field`` 均通过 ``assert_table_allowed``
  b) ``his_patient`` 触发 ``WhitelistViolationError``（code=WHITELIST_VIOLATION）
  c) ``his_user`` 触发 ``WhitelistViolationError``
  d) 空字符串 / 纯空白 触发 ``WhitelistViolationError``
  e) ``WHITELIST_TABLES`` 是 ``frozenset``，运行中无法 mutate（``add`` / ``__ior__`` 等
     抛 ``AttributeError``）
  f) 非字符串（None / int / bytes）触发 ``WhitelistViolationError``，且
     ``context.table_type`` 反映实际入参类型

补充（防御性）：
  g) stub 模式（``_stub_mode`` 被 monkeypatch 为 True）允许 ``his_test_xxx`` 临时替身表
"""

from __future__ import annotations

import pytest

from med_policy_parser.errors import WhitelistViolationError
from med_policy_parser.his_writer import (
    IS_STUB_TABLE,
    WHITELIST_TABLES,
    assert_table_allowed,
    is_table_allowed,
    whitelist as whitelist_module,
)


# ---------------------------------------------------------------------------
# a) 三个白名单表均通过 assert_table_allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    ["his_policy_rule", "his_grouper_version", "his_settlement_field"],
)
def test_assert_table_allowed_accepts_three_whitelist_tables(table: str) -> None:
    """三个白名单表都应原样返回（trim + lower-case 规范化后等于原值）。"""
    result = assert_table_allowed(table)
    assert result == table.lower()
    assert is_table_allowed(table) is True


def test_assert_table_allowed_normalises_case_and_whitespace() -> None:
    """大写 / 前后空白 → 规范化后等于小写无空白。"""
    assert assert_table_allowed("HIS_POLICY_RULE") == "his_policy_rule"
    assert assert_table_allowed("  his_grouper_version  ") == "his_grouper_version"


# ---------------------------------------------------------------------------
# b) his_patient 触发 WhitelistViolationError
# ---------------------------------------------------------------------------


def test_assert_table_allowed_rejects_his_patient() -> None:
    """业务表 ``his_patient`` 不在白名单 → 必须抛 WhitelistViolationError。"""
    with pytest.raises(WhitelistViolationError) as excinfo:
        assert_table_allowed("his_patient")

    err = excinfo.value
    assert err.code == "WHITELIST_VIOLATION"
    assert err.context["table"] == "his_patient"
    assert err.context["is_stub"] == IS_STUB_TABLE
    assert "his_policy_rule" in err.context["whitelist"]


# ---------------------------------------------------------------------------
# c) his_user 触发 WhitelistViolationError
# ---------------------------------------------------------------------------


def test_assert_table_allowed_rejects_his_user() -> None:
    """用户表 ``his_user`` 同样不允许写入 → 必须抛 WhitelistViolationError。"""
    with pytest.raises(WhitelistViolationError) as excinfo:
        assert_table_allowed("his_user")

    err = excinfo.value
    assert err.code == "WHITELIST_VIOLATION"
    assert err.context["table"] == "his_user"


# ---------------------------------------------------------------------------
# d) 空字符串 / 纯空白 触发 WhitelistViolationError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "   ", "\t", "\n", " \t \n "])
def test_assert_table_allowed_rejects_empty_and_whitespace(bad: str) -> None:
    """空串 / 纯空白 → 抛 WhitelistViolationError。"""
    with pytest.raises(WhitelistViolationError) as excinfo:
        assert_table_allowed(bad)

    err = excinfo.value
    assert err.code == "WHITELIST_VIOLATION"
    # 入参被 .strip() 后为空字符串
    assert err.context.get("whitelist") == sorted(WHITELIST_TABLES)


def test_is_table_allowed_false_for_empty_string() -> None:
    """``is_table_allowed`` 空字符串走静默路径。"""
    assert is_table_allowed("") is False
    assert is_table_allowed("   ") is False


# ---------------------------------------------------------------------------
# e) WHITELIST_TABLES 是 frozenset 且不可变
# ---------------------------------------------------------------------------


def test_whitelist_tables_is_frozenset_and_has_exactly_three_entries() -> None:
    """白名单必须是 frozenset 且恰好三个表名。"""
    assert isinstance(WHITELIST_TABLES, frozenset)
    assert len(WHITELIST_TABLES) == 3
    assert WHITELIST_TABLES == frozenset(
        {"his_policy_rule", "his_grouper_version", "his_settlement_field"}
    )


def test_whitelist_tables_cannot_be_mutated_at_runtime() -> None:
    """frozenset 不提供 add / discard / __setitem__ 等可写接口 → AttributeError。"""
    with pytest.raises(AttributeError):
        WHITELIST_TABLES.add("his_patient")  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        WHITELIST_TABLES.discard("his_policy_rule")  # type: ignore[attr-defined]
    # 长度依然为 3
    assert len(WHITELIST_TABLES) == 3


# ---------------------------------------------------------------------------
# f) 非字符串入参（None / int / bytes）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, 123, 1.5, b"his_policy_rule", ["his_policy_rule"]])
def test_assert_table_allowed_rejects_non_string(bad) -> None:
    """非字符串入参 → WhitelistViolationError 且 context 记录实际类型。"""
    with pytest.raises(WhitelistViolationError) as excinfo:
        assert_table_allowed(bad)  # type: ignore[arg-type]

    err = excinfo.value
    assert err.code == "WHITELIST_VIOLATION"
    assert err.context["table_type"] == type(bad).__name__


def test_is_table_allowed_false_for_non_string() -> None:
    """``is_table_allowed`` 对非字符串一律返回 False。"""
    assert is_table_allowed(None) is False  # type: ignore[arg-type]
    assert is_table_allowed(123) is False  # type: ignore[arg-type]
    assert is_table_allowed(b"his_policy_rule") is False  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# g) stub 模式（_stub_mode monkeypatch）允许 his_test_* 临时替身表
# ---------------------------------------------------------------------------


def test_stub_mode_allows_his_test_prefix(monkeypatch) -> None:
    """当 ``_stub_mode()`` 返回 True 时，``his_test_xxx`` 允许通过。"""
    # 默认生产模式（IS_STUB_TABLE=False）→ his_test_xxx 仍然被拒
    if not IS_STUB_TABLE:
        with pytest.raises(WhitelistViolationError):
            assert_table_allowed("his_test_smoke")

    # monkeypatch 模拟 stub 模式
    monkeypatch.setattr(whitelist_module, "_stub_mode", lambda: True)
    # 直接调用 is_table_allowed（不受模块级 IS_STUB_TABLE 缓存影响）
    assert whitelist_module.is_table_allowed("his_test_smoke") is True
    assert whitelist_module.is_table_allowed("his_test_x") is True
    # 但 his_patient 等仍被拒
    assert whitelist_module.is_table_allowed("his_patient") is False

    # 注意：模块级 assert_table_allowed 读的是 IS_STUB_TABLE（在 import 时缓存），
    # 不会因为 monkeypatch 而改变——这是预期：stub 模式需要重启进程或重新 import。
    # 该测试仅验证 is_table_allowed 路径按设计对 stub 模式敏感。


# ---------------------------------------------------------------------------
# h) 异常类型 / 错误码 完整性
# ---------------------------------------------------------------------------


def test_whitelist_violation_error_has_correct_code() -> None:
    """WhitelistViolationError 是 AppError 子类，code=WHITELIST_VIOLATION。"""
    with pytest.raises(WhitelistViolationError) as excinfo:
        assert_table_allowed("his_visit")
    err = excinfo.value
    assert hasattr(err, "code")
    assert err.code == "WHITELIST_VIOLATION"
    # AppError 的元信息
    assert err.message  # 非空
    assert isinstance(err.context, dict)
