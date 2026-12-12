"""HIS 写库白名单校验（第一关）。

设计要点
========

1. **单一真源** — ``WHITELIST_TABLES`` 是 ``his_writer`` 子包的唯一权威；
   ``mapping.tri_link`` 与 ``templates_engine.*`` 仅作辅助约束。

2. **不可变** — ``WHITELIST_TABLES`` 是 ``frozenset``，运行中无法 mutate，
   防止某次临时调试意外扩大写库面。

3. **失败安全** — 任何表名缺失 / 非字符串 / 不在白名单均抛
   ``WhitelistViolationError``（code=WHITELIST_VIOLATION），**不静默通过**，
   不允许绕过校验写入 HIS。

4. **stub 开关显式** — ``IS_STUB_TABLE`` 仅在 ``Config.is_stub=True`` 时
   为 True；生产模式下写库永远走白名单，不允许任何旁路。

异常 HTTP 等价映射见 ``errors.ERROR_HTTP_MAP`` 中 ``WHITELIST_VIOLATION -> 403``。
"""

from __future__ import annotations

from ..config import Config
from ..errors import WhitelistViolationError

# ---------------------------------------------------------------------------
# 公开常量（单一真源）
# ---------------------------------------------------------------------------

# 医保办政策文件落地 HIS 时**唯一**允许写入的三张表：
#   - his_policy_rule       政策规则 / 目录调整 / 违规负面清单
#   - his_grouper_version   grouper 版本（CHS-DRG / DIP）声明
#   - his_settlement_field  结算清单字段规范
#
# 任意外部表（包括 his_patient / his_user / his_order / his_visit 等业务表）
# 均不在白名单内——本工具**不读不写患者可识别明细**，见 README「安全与合规边界」。
WHITELIST_TABLES: frozenset[str] = frozenset(
    {
        "his_policy_rule",
        "his_grouper_version",
        "his_settlement_field",
    }
)


# ---------------------------------------------------------------------------
# stub 模式判定
# ---------------------------------------------------------------------------


def _stub_mode() -> bool:
    """当前是否处于 stub 模式（Config.is_stub=True）。

    单独抽函数便于测试时 monkeypatch，且不强制 ``Config.from_env()``
    一定被调用过——stub 模式下白名单扩展点才生效。
    """
    try:
        return Config.from_env().is_stub
    except Exception:
        # 缺省凭据时（如 import 阶段未初始化）一律视作非 stub；
        # 该路径仅作为防御，正常使用 Config.from_env() 已由 lifespan 预热。
        return False


#: 在 ``Config.is_stub=True`` 时为 True；其余场景永远 False。
#: ``IS_STUB_TABLE`` 与白名单并集**仍以白名单为准**——stub 模式只是允许
#: ``assert_table_allowed`` 多接受一个 ``his_test_stub`` 之类的临时替身表，
#: 生产模式下任何表均只走 ``WHITELIST_TABLES`` 校验。
IS_STUB_TABLE: bool = _stub_mode()


# ---------------------------------------------------------------------------
# 校验主入口
# ---------------------------------------------------------------------------


def is_table_allowed(table: str) -> bool:
    """判断表名是否在白名单（含 stub 模式扩展）。

    仅做布尔判定，不抛异常；写库前请使用 ``assert_table_allowed()``。

    stub 模式判定在调用时进行（``_stub_mode()``），不是模块级缓存，
    便于在测试中 monkeypatch 或在配置改变时即时生效。
    """
    if not isinstance(table, str) or not table:
        return False
    if table in WHITELIST_TABLES:
        return True
    if _stub_mode() and table.startswith("his_test_"):
        # stub 模式允许 ``his_test_*`` 临时替身表，用于本地 SQLite 验证。
        return True
    return False


def assert_table_allowed(table: str) -> str:
    """断言表名合法，返回规范化表名（lower-case trim）。

    入参校验：
      - ``table`` 必须是非空字符串（缺省 / 空字符串 / 非 str 均抛错）；
      - ``table`` 不在 ``WHITELIST_TABLES``（stub 模式额外允许 ``his_test_*``）。

    异常：
      :class:`WhitelistViolationError`（code=WHITELIST_VIOLATION）——写入
      表不在白名单内。HTTP 等价 403。
    """
    stub_mode = _stub_mode()

    if not isinstance(table, str):
        raise WhitelistViolationError(
            "table name must be a non-empty string",
            context={
                "table_repr": repr(table),
                "table_type": type(table).__name__,
                "whitelist": sorted(WHITELIST_TABLES),
                "is_stub": stub_mode,
            },
        )

    normalized = table.strip().lower()
    if not normalized:
        raise WhitelistViolationError(
            "table name must be a non-empty string (whitespace only)",
            context={
                "table_repr": repr(table),
                "whitelist": sorted(WHITELIST_TABLES),
                "is_stub": stub_mode,
            },
        )

    if normalized in WHITELIST_TABLES:
        return normalized

    if stub_mode and normalized.startswith("his_test_"):
        return normalized

    raise WhitelistViolationError(
        f"table {normalized!r} is not in HIS write whitelist",
        context={
            "table": normalized,
            "whitelist": sorted(WHITELIST_TABLES),
            "is_stub": stub_mode,
            "reason": "table not declared in WHITELIST_TABLES",
        },
    )
