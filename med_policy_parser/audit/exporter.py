"""审计日志按需导出（exporter）。

设计要点：

- **按需筛选**：从 ``log_dir`` 扫描所有 ``audit_log-YYYY-MM.jsonl``，
  按 ``pdf_sha256`` 精确匹配 + 时间窗口（含端点）筛选，输出 CSV 或 JSONL。
- **复用 audit_log 的事实**：文件名规则与 ``month_for_file`` 全部来自
  ``audit_log``，**不**重新定义正则 —— 这是为了保证 exporter 与
  writer 在"哪些文件是审计日志"这件事上口径一致。
- **顶层字段契约**：CSV 表头来自 ``_TOP_LEVEL_FIELDS``，由 audit_log
  单一真源导出；任何字段增减只允许在 audit_log 修改，**禁止**在
  exporter 内重复声明。
- **空结果**：
    - CSV：返回表头单行（运维 grep ``head -1`` 仍能拿到列名）
    - JSONL：返回空字符串（消费方可直接 ``json.loads`` 失败兜底）
- **时间戳字段选择**：优先取 ``apply_ts``；空时回退到 ``confirm_ts``；
  二者皆空时，**当且仅当**未指定时间窗口才把该条纳入；指定了窗口则
  视为"无时间戳，不参与窗口过滤"（与 spec.md「失败不静默」一致：
  看不到时间戳的 entry 不会因为窗口漏报而混入，也不会因为窗口错配
  而消失）。
- **依赖最小化**：仅 stdlib（csv / io / json / datetime / pathlib），
  不引入 pandas / openpyxl —— 运维可能在最小化镜像里跑 export。
- **CSV 值序列化**：标量字段 ``str(value)``；``model_calls`` 是
  list[dict]，用 ``json.dumps(..., ensure_ascii=False)`` 写单格；
  这样下游无论是 Excel 打开还是脚本再 ``json.loads`` 都能用。

不读不写 HIS、不调模型；纯本地文件读。``fmt`` 非法时抛 ``ValueError``。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from pathlib import Path
from typing import Iterable

from med_policy_parser.audit.audit_log import (
    _TOP_LEVEL_FIELDS,
    month_for_file,
)

# CSV 表头顺序：按 audit_log 文档语义排列（标识 → 元数据 → 时间 → 结果），
# 与 ``_TOP_LEVEL_FIELDS`` 字段集合保持一致；本模块是真源的**只读视图**，
# 字段增减必须先在 audit_log 改 ``_TOP_LEVEL_FIELDS``，再同步本表。
_CSV_COLUMNS: tuple[str, ...] = (
    "pdf_sha256",
    "template_id",
    "template_version",
    "policy_type",
    "effective_date",
    "clause_count",
    "mapping_count",
    "confirm_user",
    "confirm_ts",
    "apply_ts",
    "result",
    "failed_reason",
    "model_calls",
)
# 兜底校验：上表必须与 _TOP_LEVEL_FIELDS 集合一致（开发期发现漏改/多改）
assert set(_CSV_COLUMNS) == _TOP_LEVEL_FIELDS, (
    "CSV 列与 audit_log 顶层字段不一致，请同步 audit_log._TOP_LEVEL_FIELDS"
)

# 时间字段候选优先级（先 apply_ts，再 confirm_ts）
_TIMESTAMP_FIELDS: tuple[str, ...] = ("apply_ts", "confirm_ts")


def _resolve_timestamp(entry: dict) -> str:
    """从 entry 取一条非空时间戳字符串。空时返回 ``""``。"""
    for field in _TIMESTAMP_FIELDS:
        value = entry.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _parse_ts(value: str) -> datetime | None:
    """ISO-8601 解析；解析失败返回 None（不抛，避免 1 条坏数据炸整次 export）。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _entry_in_window(
    entry: dict, since: datetime | None, until: datetime | None
) -> bool:
    """判断 entry 是否落在 [since, until] 窗口内（含端点）。

    规则：
        - since / until 都为 None → 不按时间过滤，返回 True。
        - entry 时间戳为空 → 仅当 since/until 都为 None 才纳入；否则返回 False。
        - entry 时间戳可解析 → since <= ts <= until。
        - entry 时间戳不可解析 → 同"为空"处理（保守排除）。
    """
    if since is None and until is None:
        return True
    raw = _resolve_timestamp(entry)
    ts = _parse_ts(raw)
    if ts is None:
        return False
    if since is not None and ts < since:
        return False
    if until is not None and ts > until:
        return False
    return True


def _iter_log_files(log_dir: Path) -> Iterable[Path]:
    """按文件名月份升序产出所有 ``audit_log-YYYY-MM.jsonl``。

    glob 模式用字面量 ``audit_log-*.jsonl``，再用 ``month_for_file`` 二次
    校验（防 ``audit_log-2026-99.jsonl`` 之类的非月份文件混进来）。
    """
    if not log_dir.exists():
        return
    for path in sorted(log_dir.glob("audit_log-*.jsonl")):
        if month_for_file(path) is not None:
            yield path


def _read_entries(path: Path) -> Iterable[dict]:
    """逐行 json.loads 读一个 jsonl 文件，跳过空行与坏行（不抛）。"""
    with path.open("r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                # 坏行不阻塞 export；运维侧 rotate 时已隔离
                continue
            if isinstance(rec, dict):
                yield rec


def _value_for_csv(field: str, entry: dict) -> str:
    """把 entry 字段序列化为 CSV 单元字符串。"""
    if field not in entry:
        return ""
    value = entry[field]
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def export_entries(
    log_dir: Path | str,
    pdf_sha256: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    fmt: str = "csv",
) -> str:
    """从 ``log_dir`` 导出审计条目。

    参数：
        log_dir      审计日志目录（含 ``audit_log-YYYY-MM.jsonl``）
        pdf_sha256   可选；精确匹配的 PDF 指纹（None 不过滤）
        since        可选；窗口下界（含），datetime 需为 timezone-aware
                     或 naive（与 entry 解析后可比；混用会抛 TypeError）
        until        可选；窗口上界（含）
        fmt          ``"csv"`` 或 ``"jsonl"``；非法抛 ``ValueError``

    返回：
        - ``fmt="csv"``：含表头的 CSV 字符串（空结果仍返回表头单行）
        - ``fmt="jsonl"``：每行一 JSON 的字符串（空结果返回 ``""``）

    抛出：
        ``ValueError``    fmt 非法 或 since > until
    """
    if fmt not in ("csv", "jsonl"):
        raise ValueError(f"fmt 必须为 'csv' 或 'jsonl'，得到 {fmt!r}")
    if since is not None and until is not None and since > until:
        raise ValueError("since 必须早于或等于 until")

    log_dir = Path(log_dir)

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(_CSV_COLUMNS)
        for path in _iter_log_files(log_dir):
            for entry in _read_entries(path):
                if pdf_sha256 is not None and entry.get("pdf_sha256") != pdf_sha256:
                    continue
                if not _entry_in_window(entry, since, until):
                    continue
                writer.writerow([_value_for_csv(col, entry) for col in _CSV_COLUMNS])
        return buf.getvalue()

    # fmt == "jsonl"
    out_lines: list[str] = []
    for path in _iter_log_files(log_dir):
        for entry in _read_entries(path):
            if pdf_sha256 is not None and entry.get("pdf_sha256") != pdf_sha256:
                continue
            if not _entry_in_window(entry, since, until):
                continue
            out_lines.append(json.dumps(entry, ensure_ascii=False, sort_keys=True))
    return "\n".join(out_lines)


__all__ = ["export_entries"]
