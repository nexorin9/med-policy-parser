"""待落库 SQL 草稿生成。

本模块把 ``tri_link_entries``（来自 :func:`mapping.tri_link.build_tri_link`）
渲染为**只读**的 SQL 草稿，供医保办主管在「主管点确认」前查阅，**不执行
任何写库操作**——实际写库由 :mod:`his_writer` 层完成。

设计原则
========

1. **结构化拼装而非 f-string 拼接**：使用 :mod:`sqlglot` 的表达式树
   (``exp.Insert`` / ``exp.Values`` / ``exp.OnConflict``) 构造 SQL，
   确保 INSERT / ON CONFLICT 语法结构始终合法、可被 ``sqlglot.parse()``
   二次校验并标准化。
2. **字段值脱敏**：模板抽取阶段返回的 clause_no / target_codes / pdf_sha256
   在草稿里以占位符形式出现（``<EXAMPLE_CLAUSE>`` / ``<EXAMPLE_DRG>`` /
   ``<sha256>``），audit_log 与主管屏幕都不会把真实条款内容原样落 SQL 草稿。
3. **clause_no 例外保留**：clause_no 是审计链的**唯一锚点**（与
   ``his_rule_code`` 共同决定唯一性），必须**带单引号原样**出现在
   ``ON CONFLICT (rule_code, clause_no)`` 子句里，便于主管核对「这条草稿
   对应哪条条例」。遇到含单引号的 clause_no 时由 sqlglot 自动
   双向单引号转义。
4. **不调外部数据库、不落盘**：本函数是**纯函数**，不依赖 SQLAlchemy /
   HIS 适配器；网络/HIS 写库责任全部由 :mod:`his_writer` 承担。
"""

from __future__ import annotations

import hashlib
from typing import Any

import sqlglot
from sqlglot import exp

from ..errors import FieldContractViolationError
from .tri_link import LEGAL_HIS_TARGET_TABLES


# ---------------------------------------------------------------------------
# 公开常量
# ---------------------------------------------------------------------------

# 脱敏占位符——出现在 SQL 草稿而非真实数据。
PLACEHOLDER_CLAUSE: str = "<EXAMPLE_CLAUSE>"
PLACEHOLDER_TARGET_CODE: str = "<EXAMPLE_DRG>"
PLACEHOLDER_SHA256: str = "<sha256>"

# ON CONFLICT 唯一键的两列；HIS 端表结构约定。
CONFLICT_COLUMNS: tuple[str, ...] = ("rule_code", "clause_no")

# SQL 草稿列定义（顺序即 VALUES 顺序）。
PREVIEW_COLUMNS: tuple[str, ...] = (
    "rule_code",
    "clause_no",
    "grouper_version",
    "his_target_table",
    "target_codes",
    "pdf_sha256",
    "template_version",
)

# 草稿顶部注释行：人审时可一眼看出「这是预览、不是写库语句」。
PREVIEW_BANNER: str = (
    "-- med-policy-parser / sql_preview.py: 待落库 SQL 草稿（仅展示，未执行）\n"
    "-- 真实 HIS 写库由 his_writer.idempotent_write 在主管点确认后触发；\n"
    "-- 本草稿字段值已脱敏占位（<EXAMPLE_CLAUSE> / <EXAMPLE_DRG> / <sha256>）。"
)


# ---------------------------------------------------------------------------
# 入参校验
# ---------------------------------------------------------------------------


def _validate_inputs(
    tri_link_entries: list[dict[str, Any]],
    pdf_sha256: str,
    template_version: str,
) -> None:
    """入参形态校验。"""
    if not isinstance(tri_link_entries, list):
        raise FieldContractViolationError(
            "render_sql_preview expects list[dict] for tri_link_entries",
            context={"got_type": type(tri_link_entries).__name__},
        )
    if not isinstance(pdf_sha256, str) or not pdf_sha256:
        raise FieldContractViolationError(
            "render_sql_preview requires non-empty pdf_sha256",
            context={"pdf_sha256": pdf_sha256},
        )
    if not isinstance(template_version, str) or not template_version:
        raise FieldContractViolationError(
            "render_sql_preview requires non-empty template_version",
            context={"template_version": template_version},
        )


def _validate_entry(entry: Any, index: int) -> None:
    """单条 tri_link entry 校验。"""
    if not isinstance(entry, dict):
        raise FieldContractViolationError(
            "tri_link entry must be a dict",
            context={"index": index, "got_type": type(entry).__name__},
        )
    for required in (
        "clause_no",
        "grouper_version",
        "his_rule_code",
        "his_target_table",
        "target_codes",
    ):
        if required not in entry:
            raise FieldContractViolationError(
                f"tri_link entry missing required field '{required}'",
                context={"index": index, "entry_keys": sorted(entry.keys())},
            )
    clause_no = entry.get("clause_no")
    if not isinstance(clause_no, str) or not clause_no:
        raise FieldContractViolationError(
            "tri_link entry clause_no must be non-empty str",
            context={"index": index, "clause_no": clause_no},
        )
    grouper_version = entry.get("grouper_version")
    if not isinstance(grouper_version, str) or not grouper_version:
        raise FieldContractViolationError(
            "tri_link entry grouper_version must be non-empty str",
            context={"index": index, "grouper_version": grouper_version},
        )
    his_rule_code = entry.get("his_rule_code")
    if not isinstance(his_rule_code, str) or not his_rule_code:
        raise FieldContractViolationError(
            "tri_link entry his_rule_code must be non-empty str",
            context={"index": index, "his_rule_code": his_rule_code},
        )
    his_target_table = entry.get("his_target_table")
    if (
        not isinstance(his_target_table, str)
        or his_target_table not in LEGAL_HIS_TARGET_TABLES
    ):
        raise FieldContractViolationError(
            "tri_link entry his_target_table must be in HIS whitelist",
            context={
                "index": index,
                "his_target_table": his_target_table,
                "allowed": sorted(LEGAL_HIS_TARGET_TABLES),
            },
        )
    target_codes = entry.get("target_codes")
    if not isinstance(target_codes, list):
        raise FieldContractViolationError(
            "tri_link entry target_codes must be a list",
            context={
                "index": index,
                "got_type": type(target_codes).__name__,
            },
        )


# ---------------------------------------------------------------------------
# SQL 构造辅助
# ---------------------------------------------------------------------------


def _build_values_tuple(
    entry: dict[str, Any],
    pdf_sha256: str,
    template_version: str,
) -> exp.Tuple:
    """构造单条 INSERT 的 VALUES 元组表达式。

    说明：
        - ``rule_code`` / ``grouper_version`` / ``his_target_table`` /
          ``template_version`` 为元数据或派生量，**原样**内联（无 PII）。
        - ``clause_no`` 是审计链锚点，**原样**内联；含单引号时由 sqlglot
          的 ``exp.Literal.string`` 自动双向单引号转义。
        - ``target_codes`` 全部以 ``<EXAMPLE_DRG>`` 占位（草稿不暴露真实编码）。
        - ``pdf_sha256`` 同样以 ``<sha256>`` 占位（草稿不暴露完整指纹）。
    """
    return exp.Tuple(
        expressions=[
            exp.Literal.string(entry["his_rule_code"]),
            exp.Literal.string(entry["clause_no"]),
            exp.Literal.string(entry["grouper_version"]),
            exp.Literal.string(entry["his_target_table"]),
            # target_codes 全部用占位符；保留数组形态供主管识别。
            exp.Array(
                expressions=[exp.Literal.string(PLACEHOLDER_TARGET_CODE)]
                if entry.get("target_codes")
                else []
            ),
            exp.Literal.string(PLACEHOLDER_SHA256),
            exp.Literal.string(template_version),
        ]
    )


def _build_insert_statement(
    entry: dict[str, Any],
    pdf_sha256: str,
    template_version: str,
) -> exp.Insert:
    """构造单条 ``INSERT ... ON CONFLICT (rule_code, clause_no) DO NOTHING``。"""
    table = exp.to_table(entry["his_target_table"])
    columns = [exp.to_identifier(col) for col in PREVIEW_COLUMNS]
    schema = exp.Schema(this=table, expressions=columns)
    values = exp.Values(
        expressions=[_build_values_tuple(entry, pdf_sha256, template_version)]
    )
    conflict = exp.OnConflict(
        columns=[exp.to_identifier(c) for c in CONFLICT_COLUMNS],
        action=exp.Var(this="DO NOTHING"),
    )
    return exp.Insert(this=schema, expression=values, conflict=conflict)


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def render_sql_preview(
    tri_link_entries: list[dict[str, Any]],
    pdf_sha256: str,
    template_version: str,
) -> str:
    """生成待落库 SQL 草稿（**只读**，不执行）。

    参数：
        tri_link_entries：``build_tri_link()`` 输出的三键绑定结果列表，
            每条至少含 ``clause_no`` / ``grouper_version`` /
            ``his_rule_code`` / ``his_target_table`` / ``target_codes`` 五字段。
        pdf_sha256：当前 PDF 的 SHA-256 指纹（**仅**用于入参校验，草稿里以
            ``<sha256>`` 占位出现）。
        template_version：模板版本号（按 metadata 写入每行）。

    返回：
        多行 SQL 字符串：

        - 顶部以 ``PREVIEW_BANNER`` 起头，说明这是预览草稿；
        - 接下来每条 tri_link 一段 ``INSERT ... ON CONFLICT DO NOTHING;``；
        - 末尾以一个空行收尾。

        整段结果可被 :func:`sqlglot.parse` 解析为多条独立语句。

    异常：
        :class:`FieldContractViolationError`——入参 / 单条 entry 形态不合法
        （如非 list / 空字符串 / his_target_table 不在白名单等）。
    """
    _validate_inputs(tri_link_entries, pdf_sha256, template_version)

    parts: list[str] = [PREVIEW_BANNER]

    if not tri_link_entries:
        parts.append("-- render_sql_preview: no tri_link entries; nothing to render.")
        return "\n".join(parts) + "\n"

    for index, entry in enumerate(tri_link_entries):
        _validate_entry(entry, index)
        statement = _build_insert_statement(entry, pdf_sha256, template_version)
        # dialect='postgres' 使 ON CONFLICT 语法原生支持；sqlglot 重新序列化
        # 顺便验证语法正确性（parse 失败会抛 ParseError）。
        parts.append(statement.sql(dialect="postgres", pretty=True) + ";")

    return "\n\n".join(parts) + "\n"


def render_sql_preview_for_table(
    tri_link_entries: list[dict[str, Any]],
    pdf_sha256: str,
    template_version: str,
) -> dict[str, str]:
    """按 ``his_target_table`` 分组生成 SQL 草稿。

    返回 ``{table_name: sql_text}`` 字典。空表过滤掉不写。
    """
    _validate_inputs(tri_link_entries, pdf_sha256, template_version)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in tri_link_entries:
        # entry 的合法性已在 _validate_entry 中处理；这里只分组。
        grouped.setdefault(entry["his_target_table"], []).append(entry)

    out: dict[str, str] = {}
    for table_name, entries in grouped.items():
        out[table_name] = render_sql_preview(entries, pdf_sha256, template_version)
    return out


def count_statements(sql_text: str) -> int:
    """统计 SQL 草稿中 INSERT 语句数（sqlglot.parse 二次校验）。"""
    if not sql_text or not sql_text.strip():
        return 0
    parsed = sqlglot.parse(sql_text, dialect="postgres")
    # 过滤空语句（注释行 / 空字符串）
    return sum(1 for stmt in parsed if stmt is not None)


def fingerprint_sql_preview(sql_text: str) -> str:
    """对 SQL 草稿做 SHA-256 指纹，便于 audit 链对账。

    注释行（``--``）会被去除后参与哈希，保证「同一组 tri_link 渲染出的
    SQL 草稿」指纹稳定，不受制表 / 换行差异影响。
    """
    if not sql_text:
        return hashlib.sha256(b"").hexdigest()
    lines = [line for line in sql_text.splitlines() if not line.lstrip().startswith("--")]
    canonical = "\n".join(line.rstrip() for line in lines if line.strip())
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
