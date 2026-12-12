"""条款 ↔ 病组 ↔ HIS 规则三键绑定层。

本包负责把模板抽取阶段产出的 clause dict 列表，与「病组（grouper）」「HIS 规则条目」
两个外部参考对象绑定成可写库的三键关系：

- grouper_resolver：根据 target_codes 前缀解析出 grouper_version（CHS-DRG-2025-v1 /
  DIP-2025-v1 / 其它 → UNKNOWN_GROUPER）。
- tri_link：在 grouper_version 之上，叠加 HIS 规则码 ``HIS_RULE_<sha8>``，组成
  条款 ↔ 病组 ↔ HIS 规则三键绑定结构，交给 sql_preview 渲染为待落库 SQL 草稿。

不直接落库，也不直连 HIS：HIS 写库由 his_writer 包负责。
"""

from __future__ import annotations

from .grouper_resolver import (
    GROUPER_DR_2025,
    GROUPER_DIP_2025,
    resolve_grouper,
)
from .sql_preview import (
    CONFLICT_COLUMNS,
    PLACEHOLDER_CLAUSE,
    PLACEHOLDER_SHA256,
    PLACEHOLDER_TARGET_CODE,
    PREVIEW_COLUMNS,
    count_statements,
    fingerprint_sql_preview,
    render_sql_preview,
    render_sql_preview_for_table,
)
from .tri_link import (
    LEGAL_HIS_TARGET_TABLES,
    build_tri_link,
    compute_his_rule_code,
)

__all__ = [
    "CONFLICT_COLUMNS",
    "GROUPER_DR_2025",
    "GROUPER_DIP_2025",
    "LEGAL_HIS_TARGET_TABLES",
    "PLACEHOLDER_CLAUSE",
    "PLACEHOLDER_SHA256",
    "PLACEHOLDER_TARGET_CODE",
    "PREVIEW_COLUMNS",
    "build_tri_link",
    "compute_his_rule_code",
    "count_statements",
    "fingerprint_sql_preview",
    "render_sql_preview",
    "render_sql_preview_for_table",
    "resolve_grouper",
]
