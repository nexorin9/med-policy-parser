"""config.py 单元测试。"""

from __future__ import annotations

import pytest

from med_policy_parser import Config, ConfigMissingError


@pytest.fixture
def required_env(monkeypatch: pytest.MonkeyPatch):
    """设置通过校验所需的最小环境变量集合。"""

    monkeypatch.setenv("HIS_DB_URL", "sqlite:///./tmp/his_stub.db")
    monkeypatch.setenv("HIS_DB_USER", "stub_user")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub_pass")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.delenv("MODEL_TIMEOUT", raising=False)
    monkeypatch.delenv("MODEL_MAX_RETRIES", raising=False)
    monkeypatch.delenv("HIS_WRITE_TIMEOUT", raising=False)
    monkeypatch.delenv("UPLOAD_MAX_BYTES", raising=False)
    monkeypatch.delenv("AUDIT_LOG_DIR", raising=False)
    monkeypatch.delenv("SSE_HEARTBEAT_SECONDS", raising=False)


def _set_ok_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """放好非被测字段，让 from_env 走到要测的那一项。"""

    monkeypatch.setenv("HIS_DB_URL", "sqlite:///./tmp/x.db")
    monkeypatch.setenv("HIS_DB_USER", "u")
    monkeypatch.setenv("HIS_DB_PASSWORD", "p")
    monkeypatch.setenv("MODEL_BASE_URL", "http://x")
    monkeypatch.setenv("MODEL_API_KEY", "k")


def test_missing_his_db_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ok_baseline(monkeypatch)
    monkeypatch.delenv("HIS_DB_URL", raising=False)
    with pytest.raises(ConfigMissingError) as exc:
        Config.from_env()
    assert exc.value.code == "CONFIG_MISSING"
    assert exc.value.context.get("env_var") == "HIS_DB_URL"


def test_missing_model_base_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_ok_baseline(monkeypatch)
    monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    with pytest.raises(ConfigMissingError) as exc:
        Config.from_env()
    assert exc.value.context.get("env_var") == "MODEL_BASE_URL"


def test_missing_his_db_user_with_empty_string_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_ok_baseline(monkeypatch)
    monkeypatch.setenv("HIS_DB_USER", "   ")
    with pytest.raises(ConfigMissingError) as exc:
        Config.from_env()
    assert exc.value.context.get("env_var") == "HIS_DB_USER"


def test_full_config_loads_with_defaults(required_env) -> None:
    cfg = Config.from_env()
    assert cfg.his_db_url == "sqlite:///./tmp/his_stub.db"
    assert cfg.his_db_user == "stub_user"
    assert cfg.upload_max_bytes == 50 * 1024 * 1024
    assert cfg.audit_log_dir == "audit"
    assert cfg.sse_heartbeat_seconds == 1.0
    assert cfg.model_timeout == 30.0
    assert cfg.model_max_retries == 2
    assert cfg.model_name == "med-policy-parser"


def test_stub_mode_detected(required_env, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config.from_env()
    assert cfg.is_stub is True

    monkeypatch.setenv("HIS_DB_URL", "mssql+pyodbc://prod_his/prod")
    cfg2 = Config.from_env()
    assert cfg2.is_stub is False


def test_numeric_parsing_failure_surfaces_as_config_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HIS_DB_URL", "sqlite:///./tmp/x.db")
    monkeypatch.setenv("HIS_DB_USER", "u")
    monkeypatch.setenv("HIS_DB_PASSWORD", "p")
    monkeypatch.setenv("MODEL_BASE_URL", "http://x")
    monkeypatch.setenv("MODEL_API_KEY", "k")
    monkeypatch.setenv("MODEL_TIMEOUT", "not-a-number")
    with pytest.raises(ConfigMissingError):
        Config.from_env()
