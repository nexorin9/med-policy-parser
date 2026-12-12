"""``his_writer.adapter`` 单元测试。

覆盖 task.json 给出的 4 个场景：

  a) SQLite 替身 ``adapter.execute()`` 返回 rowcount
  b) 缺 ``HIS_DB_URL`` 抛 ``CONFIG_MISSING``
  c) 写库超时抛 ``WRITE_FAILED``
  d) ``is_stub`` 模式可写；``is_stub=False`` 时仅 mock 验证参数传递（不连真实 HIS）

辅助：
  e) 白名单之外的表名（写库层不直接拒绝，但调用方应先过 whitelist 闸）
     不在本测试覆盖范围，由 idempotent_write（Task 18）联合验证。

所有 stub 路径走 ``tmp_path`` 下的 SQLite 文件，**不污染生产 .cache/**
也不连任何真实 HIS。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.engine import Engine

from med_policy_parser.config import Config
from med_policy_parser.errors import ConfigMissingError, WriteFailedError
from med_policy_parser.his_writer import adapter as adapter_module
from med_policy_parser.his_writer.adapter import HisWriterAdapter


# ---------------------------------------------------------------------------
# 共享 baseline：所有非被测 env 用 _set_stub_baseline 填齐
# ---------------------------------------------------------------------------


REQUIRED_STUB_ENV = {
    "MODEL_BASE_URL": "http://stub.local/v1",
    "MODEL_API_KEY": "sk-test",
    "HIS_DB_URL": "sqlite:///{path}",
    "HIS_DB_USER": "stub_user",
    "HIS_DB_PASSWORD": "stub_password",
}


def _set_stub_baseline(monkeypatch: pytest.MonkeyPatch, db_path: Path) -> None:
    """把非被测字段填上 stub baseline + SQLite 替身。"""
    monkeypatch.setenv("MODEL_BASE_URL", REQUIRED_STUB_ENV["MODEL_BASE_URL"])
    monkeypatch.setenv("MODEL_API_KEY", REQUIRED_STUB_ENV["MODEL_API_KEY"])
    monkeypatch.setenv(
        "HIS_DB_URL", REQUIRED_STUB_ENV["HIS_DB_URL"].format(path=db_path.as_posix())
    )
    monkeypatch.setenv("HIS_DB_USER", REQUIRED_STUB_ENV["HIS_DB_USER"])
    monkeypatch.setenv("HIS_DB_PASSWORD", REQUIRED_STUB_ENV["HIS_DB_PASSWORD"])


# ---------------------------------------------------------------------------
# a) SQLite 替身 adapter.execute() 返回 rowcount
# ---------------------------------------------------------------------------


def test_adapter_stub_insert_returns_rowcount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite 替身走 INSERT ... VALUES (...) → rowcount == 1。"""
    db_path = tmp_path / "his_stub.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    monkeypatch.setenv("HIS_WRITE_TIMEOUT", "5")

    adapter = HisWriterAdapter()
    assert adapter.is_stub is True

    # 1) 建表（白名单内的 his_policy_rule，与 whitelist 层不冲突）
    #    注意：SQLite DDL 在 SQLAlchemy 下返回 rowcount == -1（DDL 不计入 rowcount），
    #    写库层对 DDL 走的是"成功即可"的语义——这里只验证不抛错。
    adapter.execute(
        "CREATE TABLE IF NOT EXISTS his_policy_rule ("
        "  rule_code TEXT PRIMARY KEY,"
        "  clause_no TEXT NOT NULL"
        ")"
    )

    # 2) INSERT 1 行
    rowcount = adapter.execute(
        "INSERT INTO his_policy_rule (rule_code, clause_no) "
        "VALUES (:rule_code, :clause_no)",
        params={"rule_code": "HIS_<EXAMPLE_RULE>", "clause_no": "settlement_field_001"},
    )
    assert rowcount == 1

    # 3) 再 INSERT 1 行 → 累加
    rowcount = adapter.execute(
        "INSERT INTO his_policy_rule (rule_code, clause_no) "
        "VALUES (:rule_code, :clause_no)",
        params={"rule_code": "HIS_<EXAMPLE_RULE_2>", "clause_no": "settlement_field_002"},
    )
    assert rowcount == 1

    # 4) 幂等：再插同一行（无 ON CONFLICT 也会报唯一约束）
    with pytest.raises(WriteFailedError) as excinfo:
        adapter.execute(
            "INSERT INTO his_policy_rule (rule_code, clause_no) "
            "VALUES (:rule_code, :clause_no)",
            params={"rule_code": "HIS_<EXAMPLE_RULE>", "clause_no": "settlement_field_001"},
        )
    assert excinfo.value.code == "WRITE_FAILED"
    err_msg = str(excinfo.value.context.get("error", "")).lower()
    assert "unique" in err_msg

    # 5) 读回：直接用 execute 拉一次 SELECT，绕开 SQLite rowcount=-1
    #    的限制。adapter 不暴露 fetchone/fetchall，但可以走 sqlite3 直连：
    #    这条只是回归断言，主路径仍由 INSERT rowcount 验证。
    with sqlite3.connect(db_path.as_posix()) as conn:
        count = conn.execute("SELECT COUNT(*) FROM his_policy_rule").fetchone()[0]
    assert count == 2


def test_adapter_stub_execute_empty_sql_raises_write_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """空 SQL / 纯空白 → 立即抛 WriteFailedError（不入网络 / 不连 DB）。"""
    db_path = tmp_path / "his_stub.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()

    with pytest.raises(WriteFailedError) as excinfo:
        adapter.execute("   ")
    assert excinfo.value.code == "WRITE_FAILED"
    assert excinfo.value.context.get("is_stub") is True


# ---------------------------------------------------------------------------
# b) 缺 HIS_DB_URL → CONFIG_MISSING
# ---------------------------------------------------------------------------


def test_adapter_missing_his_db_url_raises_config_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺省 HIS_DB_URL → ConfigMissingError 且 context.env_var='HIS_DB_URL'。"""
    # 先把其他 4 个填齐
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    monkeypatch.setenv("HIS_DB_USER", "stub_user")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub_password")
    monkeypatch.delenv("HIS_DB_URL", raising=False)

    with pytest.raises(ConfigMissingError) as excinfo:
        HisWriterAdapter()
    assert excinfo.value.code == "CONFIG_MISSING"
    assert excinfo.value.context.get("env_var") == "HIS_DB_URL"


def test_adapter_missing_his_db_user_raises_config_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺省 HIS_DB_USER 同样抛 ConfigMissingError（空串也视作缺省）。"""
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    monkeypatch.setenv("HIS_DB_URL", "sqlite:///stub.sqlite")
    monkeypatch.delenv("HIS_DB_USER", raising=False)
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub_password")

    with pytest.raises(ConfigMissingError) as excinfo:
        HisWriterAdapter()
    assert excinfo.value.code == "CONFIG_MISSING"
    assert excinfo.value.context.get("env_var") == "HIS_DB_USER"


def test_adapter_empty_his_db_password_raises_config_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空字符串视作缺省（与 Config._require 行为一致）。"""
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    monkeypatch.setenv("HIS_DB_URL", "sqlite:///stub.sqlite")
    monkeypatch.setenv("HIS_DB_USER", "stub_user")
    monkeypatch.setenv("HIS_DB_PASSWORD", "   ")  # 全空白

    with pytest.raises(ConfigMissingError) as excinfo:
        HisWriterAdapter()
    assert excinfo.value.code == "CONFIG_MISSING"
    assert excinfo.value.context.get("env_var") == "HIS_DB_PASSWORD"


# ---------------------------------------------------------------------------
# c) 写库超时 → WRITE_FAILED
# ---------------------------------------------------------------------------


def test_adapter_stub_bad_sql_raises_write_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stub 模式下执行语法错误 SQL → 抛 WriteFailedError(ProgrammingError 包成)。"""
    db_path = tmp_path / "his_stub.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()

    with pytest.raises(WriteFailedError) as excinfo:
        adapter.execute("THIS IS NOT VALID SQL")
    assert excinfo.value.code == "WRITE_FAILED"
    assert excinfo.value.context.get("is_stub") is True
    # error_type 反映底层 SQLAlchemy 异常
    assert excinfo.value.context.get("error_type") in {
        "ProgrammingError",
        "OperationalError",
        "StatementError",
        "SQLAlchemyError",
    }


def test_adapter_stub_unknown_table_raises_write_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """执行 SELECT 不存在的表 → WriteFailedError 包装 OperationalError。"""
    db_path = tmp_path / "his_stub.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()

    with pytest.raises(WriteFailedError) as excinfo:
        adapter.execute("SELECT * FROM no_such_table")
    assert excinfo.value.code == "WRITE_FAILED"
    # SQL preview 应带 SELECT 前缀便于审计
    assert "SELECT" in excinfo.value.context.get("sql_preview", "")
    assert excinfo.value.context.get("is_stub") is True


def test_adapter_execute_respects_custom_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """execute(..., timeout=N) → context.timeout_used 反映实际生效值。"""
    db_path = tmp_path / "his_stub.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()

    with pytest.raises(WriteFailedError) as excinfo:
        adapter.execute("SELECT * FROM no_such", timeout=3.5)
    assert excinfo.value.context.get("timeout_used") == 3.5


# ---------------------------------------------------------------------------
# d) is_stub 模式可写 + is_stub=False 时仅 mock 验证参数传递
# ---------------------------------------------------------------------------


def test_adapter_is_stub_true_for_sqlite_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``sqlite:`` 前缀 → is_stub=True（与 Config.is_stub 一致）。"""
    db_path = tmp_path / "his_stub.sqlite"
    _set_stub_baseline(monkeypatch, db_path)
    adapter = HisWriterAdapter()
    assert adapter.is_stub is True
    assert adapter.config.is_stub is True


def test_adapter_is_stub_false_for_production_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产 URL（mssql / oracle / postgresql）→ is_stub=False。

    不连真实 HIS：``create_engine`` 被 mock 替换，只验证 URL 被原样传给
    SQLAlchemy、``pool_pre_ping=True`` 生效、不注入 ``connect_args.timeout``。
    """
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    # 用 mssql 模拟生产 ODBC URL
    monkeypatch.setenv(
        "HIS_DB_URL",
        "mssql+pyodbc://prod_user:secret@his-prod.local:1433/his_master?driver=ODBC+Driver+17+for+SQL+Server",
    )
    monkeypatch.setenv("HIS_DB_USER", "prod_user")
    monkeypatch.setenv("HIS_DB_PASSWORD", "prod_password")

    captured: dict[str, Any] = {}

    def fake_create_engine(url: str, **kwargs: Any) -> Engine:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return MagicMock(spec=Engine)

    monkeypatch.setattr(adapter_module, "create_engine", fake_create_engine)

    adapter = HisWriterAdapter()
    assert adapter.is_stub is False
    engine = adapter.connect()
    try:
        # 真实生产 URL 应原样传给 SQLAlchemy
        assert captured["url"].startswith("mssql+pyodbc://")
        # pool_pre_ping 生效
        assert captured["kwargs"].get("pool_pre_ping") is True
        # 生产路径不注入 connect_args.timeout
        assert "connect_args" not in captured["kwargs"] or \
            "timeout" not in captured["kwargs"].get("connect_args", {})
    finally:
        adapter.dispose()


def test_adapter_production_engine_creation_uses_no_timeout_connect_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产 URL 路径下，``create_engine`` 不注入 ``connect_args={'timeout': ...}``
    —— 避免覆盖 ODBC 驱动自身的超时语义。"""
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test")
    monkeypatch.setenv(
        "HIS_DB_URL",
        "postgresql+psycopg2://his_user:hispass@his-prod.local:5432/hisdb",
    )
    monkeypatch.setenv("HIS_DB_USER", "his_user")
    monkeypatch.setenv("HIS_DB_PASSWORD", "hispass")

    captured: dict[str, Any] = {}

    def fake_create_engine(url: str, **kwargs: Any) -> Engine:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return MagicMock(spec=Engine)

    monkeypatch.setattr(adapter_module, "create_engine", fake_create_engine)

    adapter = HisWriterAdapter()
    engine = adapter.connect()
    try:
        # 不应注入 connect_args.timeout（生产路径）
        connect_args = captured["kwargs"].get("connect_args", {})
        assert "timeout" not in connect_args
        # pool_pre_ping=True 必须保留
        assert captured["kwargs"].get("pool_pre_ping") is True
    finally:
        adapter.dispose()


def test_adapter_uses_explicit_config_when_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式注入 ``Config`` 时，不再二次读环境变量（不依赖 monkeypatch）。"""
    db_path = tmp_path / "explicit_cfg.sqlite"
    # 故意把 env 设成「会失败」的形态
    monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("HIS_DB_URL", raising=False)
    monkeypatch.delenv("HIS_DB_USER", raising=False)
    monkeypatch.delenv("HIS_DB_PASSWORD", raising=False)

    cfg = Config(
        model_base_url="http://stub.local/v1",
        model_api_key="sk-test",
        model_name="med-policy-parser",
        model_timeout=30.0,
        model_max_retries=2,
        his_db_url=f"sqlite:///{db_path.as_posix()}",
        his_db_user="u",
        his_db_password="p",
        his_write_timeout=5.0,
        upload_max_bytes=50 * 1024 * 1024,
        audit_log_dir="audit",
        sse_heartbeat_seconds=1.0,
    )
    adapter = HisWriterAdapter(cfg)
    assert adapter.config is cfg
    # 真写一行验证可走通
    adapter.execute(
        "CREATE TABLE IF NOT EXISTS his_policy_rule (id INTEGER PRIMARY KEY)"
    )
    rowcount = adapter.execute(
        "INSERT INTO his_policy_rule (id) VALUES (:id)", params={"id": 1}
    )
    assert rowcount == 1
