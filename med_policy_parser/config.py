"""配置层：从环境变量集中加载凭据与开关。

- 所有 HIS / Model 的用户名 / 密钥一律从环境变量读，不接受空字符串。
- 缺省走 fail-fast 抛 ``ConfigMissingError``，由 lifespan / 入口处统一拦截。
- ``HIS_DB_URL=sqlite:///...`` 在 is_stub 模式下允许本地 SQLite 替身，
  生产应使用 SQL Server / Oracle ODBC 之类正式 DSN。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .errors import ConfigMissingError


def _require(name: str) -> str:
    val = os.environ.get(name)
    if val is None or len(val.strip()) == 0:
        raise ConfigMissingError(
            f"required env var {name!r} is missing or empty",
            context={"env_var": name},
        )
    return val


def _opt(name: str, default: str) -> str:
    val = os.environ.get(name)
    return val if val is not None and len(val.strip()) > 0 else default


@dataclass(frozen=True)
class Config:
    """运行时配置（不可变，便于在 lifespan 中预热并传递给多个组件）。"""

    # ----- Model gateway -----
    model_base_url: str
    model_api_key: str
    model_name: str
    model_timeout: float
    model_max_retries: int

    # ----- HIS 写库 -----
    his_db_url: str
    his_db_user: str
    his_db_password: str
    his_write_timeout: float

    # ----- HTTP / 上传 -----
    upload_max_bytes: int

    # ----- 审计 -----
    audit_log_dir: str
    sse_heartbeat_seconds: float

    @property
    def is_stub(self) -> bool:
        """HIS_DB_URL 是否指向 SQLite 替身（仅供测试 / 干跑使用）。"""
        return self.his_db_url.startswith("sqlite:")

    @classmethod
    def from_env(cls) -> "Config":
        try:
            return cls(
                model_base_url=_require("MODEL_BASE_URL"),
                model_api_key=_require("MODEL_API_KEY"),
                model_name=_opt("MODEL_NAME", "med-policy-parser"),
                model_timeout=float(_opt("MODEL_TIMEOUT", "30")),
                model_max_retries=int(_opt("MODEL_MAX_RETRIES", "2")),
                his_db_url=_require("HIS_DB_URL"),
                his_db_user=_require("HIS_DB_USER"),
                his_db_password=_require("HIS_DB_PASSWORD"),
                his_write_timeout=float(_opt("HIS_WRITE_TIMEOUT", "10")),
                upload_max_bytes=int(_opt("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))),
                audit_log_dir=_opt("AUDIT_LOG_DIR", "audit"),
                sse_heartbeat_seconds=float(_opt("SSE_HEARTBEAT_SECONDS", "1.0")),
            )
        except ConfigMissingError:
            raise
        except (ValueError, OSError) as e:
            raise ConfigMissingError(
                f"failed to parse env config: {e}",
                context={"error": str(e)},
            ) from e
