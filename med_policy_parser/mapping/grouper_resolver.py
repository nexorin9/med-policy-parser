"""病组（grouper）解析：把 target_codes 前缀映射到 grouper_version。

字段名 / 编码段位引用：
- ``domain/groupers/CHS-DRG分组逻辑.md``：CHS-DRG-2025-v1 的 MDC / ADRG / DRG 三段式；
- ``domain/groupers/DIP分组逻辑.md``：DIP-2025-v1 的核心病种 / 综合病种。

本模块只搬「按前缀识别 grouper 家族」的骨架，**不复制**整份字典，也不去验证
target_codes 是否真的存在于 CHS-DRG / DIP 编码表（那是 HIS 写库侧的责任）。装配
阶段若需要在内部拼接完整校验链路，再走 his_writer.adapter / sql_preview 层。
"""

from __future__ import annotations

from typing import Any

from ..errors import UnknownGrouperError


# ---------------------------------------------------------------------------
# 公开常量：grouper 版本号
# ---------------------------------------------------------------------------

GROUPER_DR_2025: str = "CHS-DRG-2025-v1"
GROUPER_DIP_2025: str = "DIP-2025-v1"

# 公开常量：合法的 grouper_version 集合，便于 sql_preview / audit 引用校验。
SUPPORTED_GROUPER_VERSIONS: frozenset[str] = frozenset(
    {GROUPER_DR_2025, GROUPER_DIP_2025}
)


def _classify_prefix(code: str) -> str | None:
    """按编码前缀识别 grouper 家族；不识别则返回 None。

    规则：
        - ``DRG`` 前缀（不区分大小写）→ CHS-DRG 家族
        - ``DIP`` 前缀（不区分大小写）→ DIP 家族
        - 其它返回 None
    """
    if not isinstance(code, str):
        return None
    upper = code.strip().upper()
    if not upper:
        return None
    if upper.startswith("DRG"):
        return GROUPER_DR_2025
    if upper.startswith("DIP"):
        return GROUPER_DIP_2025
    return None


def resolve_grouper(target_codes: list[str]) -> dict[str, Any]:
    """根据 target_codes 列表解析 grouper_version。

    参数：
        target_codes：模板抽取阶段给出的编码列表，至少含一条 DRG* 或 DIP* 编码。

    返回：
        ``{"grouper_version": str, "normalized_codes": list[str]}``
        - ``grouper_version``：单一 grouper 版本号（全部 codes 必须在同一家族）；
        - ``normalized_codes``：去空白 / 大小写归一后的编码列表（按输入顺序去重）。

    异常：
        ``UnknownGrouperError``（code=UNKNOWN_GROUPER）——以下任一情况触发：
        - ``target_codes`` 为空；
        - 任一 code 不在白名单前缀（既不是 DRG* 也不是 DIP*）；
        - codes 同时命中 DRG 与 DIP 两种前缀（混合 grouper 在本项目不收敛）。

    设计取舍：
        1) 单一 clause 必须归属到**一个** grouper 家族；混合 DRG / DIP 时由调用方拆分
           为多条 clause（模板层在抽取阶段就应拆好）。本模块不替调用方做拆分决定。
        2) ``normalized_codes`` 只做空白 / 大小写归一 + 顺序去重，不做语义重编码；
           业务侧需要重编码时由 his_writer.adapter 负责。
        3) 抛错时 ``context`` 写明「输入列表 + 已识别前缀集合 + 拒绝原因」，便于
           audit / web 层回显给医保办主管。
    """
    if not isinstance(target_codes, list):
        raise UnknownGrouperError(
            "resolve_grouper expects list[str] input",
            context={"got_type": type(target_codes).__name__},
        )
    if not target_codes:
        raise UnknownGrouperError(
            "target_codes is empty; cannot resolve grouper",
            context={"target_codes": target_codes},
        )

    versions: list[str] = []
    normalized: list[str] = []
    seen: set[str] = set()
    rejected: list[str] = []
    for raw in target_codes:
        normalized_code = raw.strip().upper() if isinstance(raw, str) else ""
        if not normalized_code:
            rejected.append(str(raw))
            continue
        version = _classify_prefix(normalized_code)
        if version is None:
            rejected.append(normalized_code)
            continue
        versions.append(version)
        if normalized_code not in seen:
            seen.add(normalized_code)
            normalized.append(normalized_code)

    if not versions:
        raise UnknownGrouperError(
            "none of the target_codes matched a known grouper prefix",
            context={
                "target_codes": list(target_codes),
                "rejected": rejected,
                "supported_prefixes": ["DRG*", "DIP*"],
            },
        )

    unique_versions = set(versions)
    if len(unique_versions) > 1:
        raise UnknownGrouperError(
            "target_codes span multiple grouper families; split into separate clauses",
            context={
                "target_codes": list(target_codes),
                "detected_versions": sorted(unique_versions),
            },
        )

    return {
        "grouper_version": versions[0],
        "normalized_codes": normalized,
    }
