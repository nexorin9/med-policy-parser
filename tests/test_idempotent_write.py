"""``his_writer.idempotent_write`` 单元测试。

覆盖 task.json 给出的 4 个场景：

  a) SQLite 替身连续写同 (rule_code, clause_no) 两次，第二次 applied_count=0
  b) 写 his_patient（非白名单）抛 WHITELIST_VIOLATION
  c) write_rules 整体异常时 per_entry 含 failed_reason
  d) confirm_user 必传（空字符串抛 CONFIRM_REQUIRED）

设计原则
========

* **真实跑通**：所有路径都基于 ``HisWriterAdapter`` + ``tmp_path`` 下的 SQLite 文件
  ，验证 ``INSERT ... ON CONFLICT (rule_code, clause_no) DO NOTHING`` 真的按预期
  返回 rowcount 0/1；不 mock adapter 内部行为。
* **凭据位**：所有 env var 仍走 ``_set_stub_baseline``，与 ``test_his_adapter.py`` 保持
  一致。
* **数据形态**：tri_link 字段值用 ``<EXAMPLE_*>`` 占位，**不**写任何真实住院号 /
  就诊号 / 身份证号 / 医保号 / 患者化名（红线）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.engine import Engine

from med_policy_parser.errors import (
    ConfirmRequiredError,
    FieldContractViolationError,
    WhitelistViolationError,
    WriteFailedError,
)
from med_policy_parser.his_writer import adapter as adapter_module
from med_policy_parser.his_writer.adapter import HisWriterAdapter
from med_policy_parser.his_writer.idempotent_write import (
    CONFLICT_COLUMNS,
    WRITE_COLUMNS,
    write_rules,
)


# ---------------------------------------------------------------------------
# 共享 baseline
# ---------------------------------------------------------------------------


REQUIRED_STUB_ENV = {
    "MODEL_BASE_URL": "http://stub.local/v1",
    "MODEL_API_KEY": "sk-test",
    "HIS_DB_URL": "sqlite:///{path}",
    "HIS_DB_USER": "stub_user",
    "HIS_DB_PASSWORD": "stub_password",
}

PDF_SHA = "a" * 64
TEMPLATE_VERSION = "2025-v1"
CONFIRM_USER = "supervisor_<EXAMPLE>"


def _set_stub_baseline(monkeypatch: pytest.MonkeyPatch, db_path: Path) -> None:
    monkeypatch.setenv("MODEL_BASE_URL", REQUIRED_STUB_ENV["MODEL_BASE_URL"])
    monkeypatch.setenv("MODEL_API_KEY", REQUIRED_STUB_ENV["MODEL_API_KEY"])
    monkeypatch.setenv(
        "HIS_DB_URL", REQUIRED_STUB_ENV["HIS_DB_URL"].format(path=db_path.as_posix())
    )
    monkeypatch.setenv("HIS_DB_USER", REQUIRED_STUB_ENV["HIS_DB_USER"])
    monkeypatch.setenv("HIS_DB_PASSWORD", REQUIRED_STUB_ENV["HIS_DB_PASSWORD"])


def _build_table(adapter: HisWriterAdapter, table: str = "his_policy_rule") -> None:
    """建白名单内的目标表，列结构与 WRITE_COLUMNS 对齐。

    PRIMARY KEY (rule_code, clause_no) 满足 ``ON CONFLICT (rule_code, clause_no)``
    的目标唯一性约束（SQLite / PostgreSQL / SQL Server 通用语义）。
    """
    assert table in {"his_policy_rule", "his_grouper_version", "his_settlement_field"}
    columns_ddl = (
        "rule_code TEXT NOT NULL,"
        "clause_no TEXT NOT NULL,"
        "grouper_version TEXT,"
        "his_target_table TEXT,"
        "target_codes TEXT,"
        "pdf_sha256 TEXT,"
        "template_version TEXT,"
        "PRIMARY KEY (rule_code, clause_no)"
    )
    adapter.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns_ddl})")


def _make_entry(
    *,
    rule_code: str = "HIS_<EXAMPLE_RULE_001>",
    clause_no: str = "settlement_field_<EXAMPLE_001>",
    grouper_version: str = "2025-DR",
    his_target_table: str = "his_policy_rule",
    target_codes: list[str] | None = None,
) -> dict[str, Any]:
    if target_codes is None:
        target_codes = ["<EXAMPLE_DRG_A01>", "<EXAMPLE_DRG_B02>"]
    return {
        "clause_no": clause_no,
        "grouper_version": grouper_version,
        "his_rule_code": rule_code,
        "his_target_table": his_target_table,
        "target_codes": target_codes,
    }


# ---------------------------------------------------------------------------
# a) SQLite 替身连续写同 (rule_code, clause_no) 两次，第二次 applied_count=0
# ---------------------------------------------------------------------------


def test_idempotent_write_same_key_second_time_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同 (rule_code, clause_no) 重传：首次 applied_count=1，二次 applied_count=0
    且 skipped_count=1，per_entry 第二条 status='skipped'。

    验证 INSERT ... ON CONFLICT DO NOTHING 在 SQLite 替身上的真实表现。
    """
    db_path = tmp_path / "his_idem.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)

    entry = _make_entry()

    # 第 1 次：INSERT 真成功
    summary_1 = write_rules(
        adapter, [entry], PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER
    )
    assert summary_1["applied_count"] == 1
    assert summary_1["skipped_count"] == 0
    assert summary_1["error_count"] == 0
    assert summary_1["per_entry"][0]["status"] == "applied"
    assert summary_1["per_entry"][0]["rowcount"] == 1

    # 第 2 次：相同 entry → ON CONFLICT DO NOTHING → rowcount=0
    summary_2 = write_rules(
        adapter, [entry], PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER
    )
    assert summary_2["applied_count"] == 0
    assert summary_2["skipped_count"] == 1
    assert summary_2["error_count"] == 0
    assert summary_2["per_entry"][0]["status"] == "skipped"
    assert summary_2["per_entry"][0]["rowcount"] == 0

    # 数据库里只有 1 行
    with sqlite3.connect(db_path.as_posix()) as conn:
        count = conn.execute("SELECT COUNT(*) FROM his_policy_rule").fetchone()[0]
    assert count == 1


def test_idempotent_write_mixed_keys_applied_and_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """混合键：1 条已存在 + 1 条新 + 1 条跨表 → applied=1, skipped=1, applied=1。"""
    db_path = tmp_path / "his_mixed.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)
    _build_table(adapter, "his_settlement_field")

    # 预插一条
    pre_entry = _make_entry(
        rule_code="HIS_<EXAMPLE_RULE_PREDUP>",
        clause_no="settlement_field_<EXAMPLE_PREDUP>",
    )
    write_rules(adapter, [pre_entry], PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER)

    # 三条混合
    entries = [
        pre_entry,                                            # 重复 → skipped
        _make_entry(                                          # 新 → applied
            rule_code="HIS_<EXAMPLE_RULE_NEW>",
            clause_no="settlement_field_<EXAMPLE_NEW>",
        ),
        _make_entry(                                          # 跨表新 → applied
            rule_code="HIS_<EXAMPLE_RULE_SF>",
            clause_no="settlement_field_<EXAMPLE_SF>",
            his_target_table="his_settlement_field",
        ),
    ]
    summary = write_rules(adapter, entries, PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER)
    assert summary["applied_count"] == 2
    assert summary["skipped_count"] == 1
    assert summary["error_count"] == 0
    assert [r["status"] for r in summary["per_entry"]] == ["skipped", "applied", "applied"]


# ---------------------------------------------------------------------------
# b) 写 his_patient（非白名单）抛 WHITELIST_VIOLATION
# ---------------------------------------------------------------------------


def test_idempotent_write_non_whitelist_table_raises_whitelist_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """his_patient 未经白名单校验 → WhitelistViolationError(WHITELIST_VIOLATION)。

    即便 adapter.execute 本身可能能写（白名单是上游闸），write_rules 必须在
    assert_table_allowed 这一步拒绝。
    """
    db_path = tmp_path / "his_whitelist.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()

    bad_entry = _make_entry(
        rule_code="HIS_<EXAMPLE_RULE_BAD>",
        clause_no="settlement_field_<EXAMPLE_BAD>",
        his_target_table="his_patient",
    )

    with pytest.raises(WhitelistViolationError) as excinfo:
        write_rules(
            adapter, [bad_entry], PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER
        )
    assert excinfo.value.code == "WHITELIST_VIOLATION"
    assert excinfo.value.context.get("table") == "his_patient"

    # 关键断言：未落库
    with sqlite3.connect(db_path.as_posix()) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    # his_patient 不应被创建（白名单外）
    assert "his_patient" not in tables


def test_idempotent_write_partial_whitelist_violation_collects_failed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部分条目非白名单：per_entry 含 failed_reason，整体仍抛 WriteFailedError。"""
    db_path = tmp_path / "his_partial.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)

    good_entry = _make_entry()
    bad_entry = _make_entry(
        rule_code="HIS_<EXAMPLE_RULE_BAD2>",
        clause_no="settlement_field_<EXAMPLE_BAD2>",
        his_target_table="his_patient",
    )
    bad_entry_2 = _make_entry(
        rule_code="HIS_<EXAMPLE_RULE_BAD3>",
        clause_no="settlement_field_<EXAMPLE_BAD3>",
        his_target_table="his_settlement_detail",
    )

    with pytest.raises(WriteFailedError) as excinfo:
        write_rules(
            adapter,
            [good_entry, bad_entry, bad_entry_2],
            PDF_SHA,
            TEMPLATE_VERSION,
            CONFIRM_USER,
        )
    assert excinfo.value.code == "WRITE_FAILED"
    # 写库失败的 context 里 per_entry 必须含 failed_reason
    per_entry = excinfo.value.context["per_entry"]
    statuses = [r["status"] for r in per_entry]
    assert statuses == ["applied", "error", "error"]
    # error 条目有 failed_reason
    assert per_entry[1]["failed_reason"]
    assert per_entry[2]["failed_reason"]
    # pdf_sha256 必带
    assert excinfo.value.context["pdf_sha256"] == PDF_SHA
    # 计数
    assert excinfo.value.context["applied_count"] == 1
    assert excinfo.value.context["error_count"] == 2


# ---------------------------------------------------------------------------
# c) write_rules 整体异常时 per_entry 含 failed_reason
# ---------------------------------------------------------------------------


def test_idempotent_write_raises_with_per_entry_failed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """adapter.execute 抛 WriteFailedError（模拟真实 HIS 端超时）→ per_entry 含
    failed_reason，整体抛 WriteFailedError。
    """
    db_path = tmp_path / "his_exc.sqlite"
    _set_stub_baseline(monkeypatch, db_path)

    # 用一个 MagicMock 模拟 adapter，让每次 execute 都抛错
    fake_adapter = MagicMock(spec=HisWriterAdapter)
    fake_adapter.execute.side_effect = WriteFailedError(
        "simulated write timeout",
        context={"error_type": "OperationalError", "timeout_used": 5.0},
    )

    entries = [
        _make_entry(
            rule_code="HIS_<EXAMPLE_RULE_E1>",
            clause_no="settlement_field_<EXAMPLE_E1>",
        ),
        _make_entry(
            rule_code="HIS_<EXAMPLE_RULE_E2>",
            clause_no="settlement_field_<EXAMPLE_E2>",
        ),
    ]

    with pytest.raises(WriteFailedError) as excinfo:
        write_rules(
            fake_adapter, entries, PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER
        )

    # 关键：整体异常时 per_entry 仍带 failed_reason
    per_entry = excinfo.value.context["per_entry"]
    assert len(per_entry) == 2
    assert all(r["status"] == "error" for r in per_entry)
    assert all("failed_reason" in r for r in per_entry)
    assert all(r["failed_reason"] for r in per_entry)
    # pdf_sha256 必带
    assert excinfo.value.context["pdf_sha256"] == PDF_SHA
    assert excinfo.value.context["template_version"] == TEMPLATE_VERSION
    assert excinfo.value.context["confirm_user"] == CONFIRM_USER
    # 调用次数 == 2（每条都试过一次）
    assert fake_adapter.execute.call_count == 2


def test_idempotent_write_collects_first_entry_error_then_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部分 entry 失败（adapter 抛错）→ 后续 entry 仍尝试 → 最终抛 WriteFailedError。"""
    db_path = tmp_path / "his_continue.sqlite"
    _set_stub_baseline(monkeypatch, db_path)

    fake_adapter = MagicMock(spec=HisWriterAdapter)

    # 第 1、3 次抛错；第 2、4 次返回 rowcount
    def side_effect(sql: str, params: Any = None, *, timeout: Any = None) -> int:
        if params["rule_code"] in {
            "HIS_<EXAMPLE_RULE_FAIL1>",
            "HIS_<EXAMPLE_RULE_FAIL2>",
        }:
            raise WriteFailedError(
                f"row {params['rule_code']} failed",
                context={"error_type": "OperationalError"},
            )
        return 1

    fake_adapter.execute.side_effect = side_effect

    entries = [
        _make_entry(
            rule_code="HIS_<EXAMPLE_RULE_FAIL1>",
            clause_no="settlement_field_<EXAMPLE_F1>",
        ),
        _make_entry(
            rule_code="HIS_<EXAMPLE_RULE_OK>",
            clause_no="settlement_field_<EXAMPLE_OK>",
        ),
        _make_entry(
            rule_code="HIS_<EXAMPLE_RULE_FAIL2>",
            clause_no="settlement_field_<EXAMPLE_F2>",
        ),
    ]
    with pytest.raises(WriteFailedError) as excinfo:
        write_rules(
            fake_adapter, entries, PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER
        )
    per_entry = excinfo.value.context["per_entry"]
    assert [r["status"] for r in per_entry] == ["error", "applied", "error"]
    assert excinfo.value.context["applied_count"] == 1
    assert excinfo.value.context["error_count"] == 2
    # 4 次调用
    assert fake_adapter.execute.call_count == 3


# ---------------------------------------------------------------------------
# d) confirm_user 必传（空字符串抛 CONFIRM_REQUIRED）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_confirm",
    [
        "",
        "   ",
        "\t",
        "\n",
    ],
)
def test_idempotent_write_empty_confirm_user_raises_confirm_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_confirm: str,
) -> None:
    """confirm_user 空 / 纯空白 → ConfirmRequiredError(CONFIRM_REQUIRED, HTTP 409)。

    即便 adapter 已经能连、写库逻辑也已就绪，也必须在调用入口挡掉——这是
    audit 链可追溯的前提。
    """
    db_path = tmp_path / "his_confirm.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)

    with pytest.raises(ConfirmRequiredError) as excinfo:
        write_rules(
            adapter, [_make_entry()], PDF_SHA, TEMPLATE_VERSION, bad_confirm
        )
    assert excinfo.value.code == "CONFIRM_REQUIRED"
    assert "confirm_user" in str(excinfo.value.context)


def test_idempotent_write_confirm_user_is_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """confirm_user 前后空白会被 trim，且 trim 后非空才放行。"""
    db_path = tmp_path / "his_trim.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)

    summary = write_rules(
        adapter,
        [_make_entry()],
        PDF_SHA,
        TEMPLATE_VERSION,
        f"  {CONFIRM_USER}  ",
    )
    assert summary["confirm_user"] == CONFIRM_USER


def test_idempotent_write_missing_fields_raises_field_contract_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """entry 缺关键字段（如 his_rule_code）→ FieldContractViolationError。"""
    db_path = tmp_path / "his_missing.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)

    bad_entry: dict[str, Any] = {
        "clause_no": "settlement_field_<EXAMPLE_M>",
        "grouper_version": "2025-DR",
        "his_target_table": "his_policy_rule",
        "target_codes": ["<EXAMPLE_DRG_X>"],
        # 故意缺 his_rule_code
    }
    with pytest.raises(FieldContractViolationError) as excinfo:
        write_rules(
            adapter, [bad_entry], PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER
        )
    assert excinfo.value.code == "FIELD_CONTRACT_VIOLATION"


# ---------------------------------------------------------------------------
# 公开常量自检
# ---------------------------------------------------------------------------


def test_write_columns_and_conflict_columns_consistent() -> None:
    """WRITE_COLUMNS 必须含 rule_code / clause_no 之一（用于 ON CONFLICT 子句）。"""
    assert "rule_code" in WRITE_COLUMNS
    assert "clause_no" in WRITE_COLUMNS
    # CONFLICT_COLUMNS 与 WRITE_COLUMNS 至少共享这两列
    for col in CONFLICT_COLUMNS:
        assert col in WRITE_COLUMNS


def test_idempotent_write_target_codes_serialized_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """target_codes 列表在 SQLite 上以 JSON 文本入库，编码不被 \\uXXXX 转义。"""
    db_path = tmp_path / "his_json.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    _build_table(adapter)

    entry = _make_entry(
        target_codes=["<EXAMPLE_DRG_甲类>", "<EXAMPLE_DRG_乙类>"],
    )
    summary = write_rules(adapter, [entry], PDF_SHA, TEMPLATE_VERSION, CONFIRM_USER)
    assert summary["applied_count"] == 1

    with sqlite3.connect(db_path.as_posix()) as conn:
        row = conn.execute(
            "SELECT target_codes FROM his_policy_rule WHERE rule_code=?",
            ("HIS_<EXAMPLE_RULE_001>",),
        ).fetchone()
    assert row is not None
    parsed = json.loads(row[0])
    assert parsed == ["<EXAMPLE_DRG_甲类>", "<EXAMPLE_DRG_乙类>"]
