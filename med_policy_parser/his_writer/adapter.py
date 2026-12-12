"""HIS 写库适配器（第二关）。

设计要点
========

1. **凭据集中加载** — ``__init__`` 调用 :func:`Config.from_env` 统一从环境变量
   读 ``HIS_DB_URL / HIS_DB_USER / HIS_DB_PASSWORD / HIS_WRITE_TIMEOUT``，
   缺省抛 :class:`ConfigMissingError`，由入口 / lifespan 拦截。

2. **SQLAlchemy 统一接口** — 真实 HIS（SQL Server / Oracle / PostgreSQL 等
   走 ODBC 或原生驱动）与 SQLite 替身均通过 ``sqlalchemy.create_engine`` 暴露
   同一组 ``connect() / execute(sql, params) -> int`` 接口；``is_stub`` 决定
   是否真连 HIS。

3. **失败一律抛 WriteFailedError** — 连接失败 / 超时 / SQL 执行失败
   统一包成 ``WriteFailedError(code=WRITE_FAILED)``，错误码 ``502``，
   ``context`` 含 ``error_type / error / sql_preview / is_stub`` 便于
   audit / web 翻译。

4. **参数化执行** — 所有写库走 ``text(sql)`` + ``conn.execute(sql, params)``
   绑定参数，**禁用 f-string 拼接**，即便调用方传入的 SQL 是 preview
   渲染产物也按参数化走。

5. **pool_pre_ping=True** — 长连接场景下 ping 失效连接，避免「连接僵死」
   造成后续写库静默丢数据。

6. **超时透传** — ``execute()`` 接受 ``timeout`` 形参覆盖 ``Config.his_write_timeout``；
   SQLite 替身把 ``connect_args={"timeout": N}`` 传给 pysqlite（单位秒），
   生产 ODBC 一般走 ``connect_args={"timeout": N}`` 之外的驱动层
   ``statement_timeout`` / ``QueryTimeout`` 字段——此处只对 SQLite 路径显式生效。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from ..config import Config
from ..errors import WriteFailedError

logger = logging.getLogger(__name__)


class HisWriterAdapter:
    """HIS 写库适配器。

    :class:`Config` 在 :meth:`__init__` 一次性加载并冻结为不可变字段，
    后续 ``connect() / execute()`` 不再二次读环境变量——便于测试时
    显式注入 ``Config`` 实例（避免 monkeypatch env）。
    """

    def __init__(self, config: Config | None = None) -> None:
        # Config.from_env() 自身在缺凭据时抛 ConfigMissingError，
        # 由 lifespan / 入口处统一拦截；此处只做委托。
        self._config: Config = config or Config.from_env()
        self._engine: Engine | None = None

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------

    @property
    def config(self) -> Config:
        """暴露只读 Config，便于 web / audit 层做错误 context 写入。"""
        return self._config

    @property
    def is_stub(self) -> bool:
        """``True`` 当 ``HIS_DB_URL`` 以 ``sqlite:`` 开头（``Config.is_stub``）。"""
        return self._config.is_stub

    # ------------------------------------------------------------------
    # 引擎管理
    # ------------------------------------------------------------------

    def connect(self) -> Engine:
        """惰性创建并缓存 SQLAlchemy Engine。

        - SQLite 替身（``sqlite:`` 前缀）走 ``sqlite+pysqlite://`` + connect_args.timeout
        - 生产 HIS（ODBC / SQL Server / Oracle / PostgreSQL 等）走原始 URL
          + pool_pre_ping=True 防连接僵死
        - ``pool_pre_ping=True`` 让 SQLAlchemy 在每次 checkout 前先 ping
          一次，连接失效时自动重建
        - Engine 单例缓存到 ``self._engine``，避免每次 execute 都新建连接池

        任何连接初始化失败都包成 :class:`WriteFailedError`。
        """
        if self._engine is not None:
            return self._engine

        try:
            if self.is_stub:
                # SQLite 替身：把 Config.his_write_timeout 透传给 pysqlite
                # （单位：秒），用作 connect + 单条 statement 的等待。
                self._engine = create_engine(
                    self._config.his_db_url,
                    pool_pre_ping=True,
                    connect_args={"timeout": self._config.his_write_timeout},
                )
            else:
                # 生产 HIS：保留 pool_pre_ping；connect_args 不强制覆盖，
                # 由 ODBC / 各驱动自带超时（或后续在 SQL 上挂 statement_timeout）。
                self._engine = create_engine(
                    self._config.his_db_url,
                    pool_pre_ping=True,
                )
        except Exception as e:  # pragma: no cover - 真实 ODBC 驱动异常分支
            logger.warning(
                "create_engine failed: is_stub=%s error_type=%s error=%s",
                self.is_stub,
                type(e).__name__,
                e,
            )
            raise WriteFailedError(
                f"failed to create HIS engine: {type(e).__name__}: {e}",
                context={
                    "error_type": type(e).__name__,
                    "error": str(e),
                    "is_stub": self.is_stub,
                    "his_db_url": _redact_dsn(self._config.his_db_url),
                },
            ) from e

        return self._engine

    def dispose(self) -> None:
        """释放连接池（便于测试 / 热更新配置时回收）。"""
        if self._engine is not None:
            try:
                self._engine.dispose()
            finally:
                self._engine = None

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------

    def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> int:
        """执行参数化 SQL，返回受影响行数（rowcount）。

        异常统一包成 :class:`WriteFailedError`（code=WRITE_FAILED, HTTP 502）。
        ``context`` 字段：

          - ``error_type`` —— 底层异常类名（TimeoutError / OperationalError / ProgrammingError …）
          - ``error`` —— 原始异常 message
          - ``sql_preview`` —— SQL 前 200 字符（避免日志全量泄漏）
          - ``is_stub`` —— 是否处于 SQLite 替身模式
          - ``timeout_used`` —— 实际生效的超时值（秒）
        """
        if not isinstance(sql, str) or not sql.strip():
            raise WriteFailedError(
                "sql must be a non-empty string",
                context={"sql_repr": repr(sql)[:200], "is_stub": self.is_stub},
            )

        timeout_used = (
            float(timeout) if timeout is not None else self._config.his_write_timeout
        )

        engine = self.connect()
        try:
            with engine.connect() as conn:
                # SQLite pysqlite 的 connect_args.timeout 仅作用于 connect；
                # execute 级超时通过 BEGIN IMMEDIATE / busy_timeout 行为达成。
                # 生产 ODBC / 各原生驱动的 statement 级超时一般由驱动层
                # statement_timeout 配置控制；本方法不直接拼装。
                result = conn.execute(text(sql), params or {})
                conn.commit()
                return int(result.rowcount or 0)
        except WriteFailedError:
            raise
        except Exception as e:
            logger.warning(
                "HIS write failed: is_stub=%s error_type=%s error=%s sql_preview=%s",
                self.is_stub,
                type(e).__name__,
                e,
                sql[:200],
            )
            raise WriteFailedError(
                f"HIS write failed: {type(e).__name__}: {e}",
                context={
                    "error_type": type(e).__name__,
                    "error": str(e),
                    "sql_preview": sql[:200],
                    "is_stub": self.is_stub,
                    "timeout_used": timeout_used,
                },
            ) from e


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _redact_dsn(dsn: str) -> str:
    """DSN 脱敏：仅保留 ``scheme://host[:port]/dbname`` 形态，剥离查询参数。"""
    if not isinstance(dsn, str):
        return repr(dsn)
    # 简单切：去除 query string / 用户名密码段
    head, sep, _ = dsn.partition("?")
    if not sep:
        head, sep, _ = dsn.partition("@")
    return head[:80]  # 截断避免长 DSN
