"""med_policy_parser.his_writer — HIS 写库层。

分层（按 task 顺序推进，每一层独立可测）:

  1. ``whitelist``            — 表名白名单校验，第一关。
  2. ``adapter``              — SQL/ODBC 与 SQLite 替身适配器（凭据 + 超时）。
  3. ``idempotent_write``     — 参数化 INSERT ON CONFLICT DO NOTHING 写库主入口。

白名单 (``WHITELIST_TABLES``) 是本子包的单一真源；``mapping.tri_link`` 与
``templates_engine.*`` 仅作辅助校验，**真正落库前仍以本模块为准**。

凭据位：所有连接信息由 ``Config`` 统一从环境变量加载，缺省 ``fail-fast``。
"""

from __future__ import annotations

from .adapter import HisWriterAdapter
from .idempotent_write import (
    CONFLICT_COLUMNS,
    WRITE_COLUMNS,
    write_rules,
)
from .whitelist import (
    IS_STUB_TABLE,
    WHITELIST_TABLES,
    assert_table_allowed,
    is_table_allowed,
)

__all__ = [
    "WHITELIST_TABLES",
    "assert_table_allowed",
    "is_table_allowed",
    "IS_STUB_TABLE",
    "HisWriterAdapter",
    "WRITE_COLUMNS",
    "CONFLICT_COLUMNS",
    "write_rules",
]
