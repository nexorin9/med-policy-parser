"""cli/doctor.py — 三方版本对齐健康检查核心实现。

职责单一：

- :func:`check_template_health` 扫 ``templates/``、``domain/dictionaries/``、
  ``domain/groupers/`` 三处资源的 frontmatter ``version`` 字段，
  返回含 ``current_dict_version`` / ``current_template_version`` /
  ``current_grouper_version`` / ``is_in_sync`` / ``diffs`` 的 dict。
- :func:`write_report` 把 health dict 序列化为 JSON 落盘，
  默认落 ``reports/template_health.json``。

设计原则：

1. **容错而非崩**：任一目录缺失或 frontmatter 不规范时，函数返回
   ``is_in_sync=False`` + 详细 diffs，**不抛异常**。这与
   ``commands.cmd_doctor`` 一致；CI 在仓库尚未挂字典资产时也能跑出可读报告。
2. **失败显式**：grouper 缺失是「**配置缺失**」级别的问题，调用方若选择
   ``raise_on_missing=True``，会抛 :class:`ConfigMissingError`（避免线上无人值守
   时被静默忽略）。
3. **不依赖 PyYAML**：frontmatter 解析走单行 ``key: value`` 正则，
   满足模板 / 字典 / grouper 的最小 frontmatter 用法。
4. **可独立单测**：本模块不耦合 argparse，也不写 stdout；
   行为完全可由 ``tests/test_doctor.py`` 验证。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from med_policy_parser.errors import ConfigMissingError


# 单行 ``key: value`` 解析（不依赖 PyYAML）。
_FRONTMATTER_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*?)\s*$")


def parse_frontmatter(path: Path) -> dict[str, str]:
    """解析 ``---\\nkey: value\\n---\\n…`` 风格 frontmatter。

    容错：缺 ``---`` 包裹、缺字段、空文件、文件不可读均返回 ``{}``，不抛异常。
    去尾部 yaml 风格引号。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    block = text[3:end].strip()
    out: dict[str, str] = {}
    for line in block.splitlines():
        m = _FRONTMATTER_RE.match(line.strip())
        if not m:
            continue
        key, value = m.group(1), m.group(2)
        value = value.strip().strip('"').strip("'")
        out[key] = value
    return out


def scan_resource_versions(
    root: Path, fm_key: str = "version"
) -> tuple[str | None, list[dict[str, str]]]:
    """扫 ``root`` 下所有 ``.md`` 文件的 frontmatter，聚合 ``fm_key``。

    返回 ``(declared_version, scanned)``：

    - ``declared_version`` 为唯一版本字符串；多版本返回 ``None`` 表示冲突。
    - ``scanned`` 为 ``[{file, version, kind}]`` 列表，便于报告 diff。
    - 目录不存在时返回 ``(None, [])``。
    """
    if not root.exists():
        return (None, [])
    scanned: list[dict[str, str]] = []
    versions: set[str] = set()
    for path in sorted(root.rglob("*.md")):
        meta = parse_frontmatter(path)
        ver = meta.get(fm_key, "")
        if ver:
            scanned.append({"file": str(path), "version": ver, "kind": root.name})
            versions.add(ver)
    if len(versions) == 1:
        return (next(iter(versions)), scanned)
    if not versions:
        return (None, scanned)
    return (None, scanned)


def _build_diffs(
    t_scanned: list[dict[str, str]],
    tv: str | None,
    d_scanned: list[dict[str, str]],
    dv: str | None,
    g_scanned: list[dict[str, str]],
    gv: str | None,
) -> list[dict[str, str]]:
    """根据三方扫描结果生成 diffs 列表。

    - 目录无 frontmatter：action=MISSING
    - 同一目录内多版本：action=DIVERGENT（每条记录一行）
    - 跨资源版本号不一致：action=MISMATCH（与"基准版本"不一致的每方一行）

    "基准版本" = 出现次数最多的非 None 版本号；若无多数，则取字典序最大的
    一份以保持确定性输出。这样 templates / dictionaries / groupers 任意
    一方版本落后时都会被点名，而不是只在 is_in_sync=False 上沉默。
    """
    diffs: list[dict[str, str]] = []

    # 1) 目录缺失 / 同目录多版本
    for scanned, declared, kind in (
        (t_scanned, tv, "templates"),
        (d_scanned, dv, "dictionaries"),
        (g_scanned, gv, "groupers"),
    ):
        if not scanned:
            diffs.append(
                {
                    "resource": kind,
                    "declared": "",
                    "expected": "directory exists with frontmatter version",
                    "action": "MISSING",
                }
            )
        elif declared is None and len({r["version"] for r in scanned}) > 1:
            for row in scanned:
                diffs.append(
                    {
                        "resource": kind,
                        "declared": row["version"],
                        "expected": "all entries same version",
                        "action": "DIVERGENT",
                    }
                )

    # 2) 跨资源版本号不一致：以多数为基准，落单方发 MISMATCH
    triples = (
        ("templates", tv),
        ("dictionaries", dv),
        ("groupers", gv),
    )
    present = [(k, v) for k, v in triples if v is not None]
    if len(present) >= 2:
        # 多数版本；同票取字典序最大以保持确定性
        from collections import Counter

        counter = Counter(v for _, v in present)
        max_count = max(counter.values())
        candidates = [v for v, c in counter.items() if c == max_count]
        baseline = max(candidates)
        for kind, declared in triples:
            if declared is None:
                continue
            if declared != baseline:
                diffs.append(
                    {
                        "resource": kind,
                        "declared": declared,
                        "expected": baseline,
                        "action": "MISMATCH",
                    }
                )

    return diffs


def check_template_health(
    templates_dir: str | Path,
    dict_dir: str | Path,
    groupers_dir: str | Path,
    *,
    raise_on_missing: bool = False,
) -> dict[str, Any]:
    """扫 templates/、domain/dictionaries/、domain/groupers/ 三处资源的
    frontmatter ``version`` 字段，返回 health dict。

    返回字段：

    - ``checked_at`` (ISO 8601 UTC)
    - ``templates_dir`` / ``dictionaries_dir`` / ``groupers_dir`` (绝对路径字符串)
    - ``current_template_version`` / ``current_dict_version`` / ``current_grouper_version``
      （``str | None``，目录缺失或版本冲突时为 ``None``）
    - ``is_in_sync`` (bool)
    - ``diffs`` (list of {resource, declared, expected, action})

    ``raise_on_missing=True`` 时：若 grouper 目录缺失或无可解析 frontmatter，
    抛 :class:`ConfigMissingError`；templates / dictionaries 缺失仅进入 diffs 不抛。
    grouper 缺失是「配置缺」级别：医保办与信息科在跑前必须先挂资产。
    """
    t_root = Path(templates_dir)
    d_root = Path(dict_dir)
    g_root = Path(groupers_dir)

    tv, t_scanned = scan_resource_versions(t_root, fm_key="version")
    dv, d_scanned = scan_resource_versions(d_root, fm_key="version")
    gv, g_scanned = scan_resource_versions(g_root, fm_key="version")

    if raise_on_missing and not g_scanned:
        raise ConfigMissingError(
            "groupers_dir 缺失或无可解析 frontmatter version",
            context={
                "groupers_dir": str(g_root),
                "templates_version": tv,
                "dict_version": dv,
            },
        )

    diffs = _build_diffs(t_scanned, tv, d_scanned, dv, g_scanned, gv)
    is_in_sync = (
        (tv is not None)
        and (dv is not None)
        and (gv is not None)
        and (tv == dv == gv)
    )

    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "templates_dir": str(t_root),
        "dictionaries_dir": str(d_root),
        "groupers_dir": str(g_root),
        "current_template_version": tv,
        "current_dict_version": dv,
        "current_grouper_version": gv,
        "is_in_sync": is_in_sync,
        "diffs": diffs,
    }


def write_report(health: dict[str, Any], output_path: str | Path) -> Path:
    """把 health dict 序列化为 JSON 落盘。返回写入路径。"""
    p = Path(output_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(health, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return p


__all__ = [
    "check_template_health",
    "parse_frontmatter",
    "scan_resource_versions",
    "write_report",
]
