"""审计 exporter.py 的测试。

覆盖（与 task.json 第 21 条 steps 一一对应）：
    a) 按 pdf_sha256 筛选返回正确行数
    b) 按 since / until 窗口筛选正确
    c) csv 格式含表头
    d) jsonl 格式每行一合法 JSON
    e) 时间窗口边界 inclusive
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from med_policy_parser.audit import AuditLogger, export_entries


# ---------------------------------------------------------------------------
# 工具：构造样例 entry（与 audit_log._TOP_LEVEL_FIELDS 对齐）
# ---------------------------------------------------------------------------


def _make_entry(
    *,
    pdf_sha256: str,
    result: str = "applied",
    apply_ts: str = "2026-01-15T09:00:00+00:00",
    confirm_ts: str = "2026-01-15T08:00:00+00:00",
    template_id: str = "settlement_field",
    template_version: str = "v2026-01",
    clause_count: int = 5,
    mapping_count: int = 3,
    failed_reason: str = "",
) -> dict:
    return {
        "pdf_sha256": pdf_sha256,
        "template_id": template_id,
        "template_version": template_version,
        "policy_type": "apply",
        "effective_date": "2026-01-01",
        "clause_count": clause_count,
        "mapping_count": mapping_count,
        "confirm_user": "li_lead",
        "confirm_ts": confirm_ts,
        "apply_ts": apply_ts,
        "result": result,
        "failed_reason": failed_reason,
        "model_calls": [],
    }


# ---------------------------------------------------------------------------
# (a) 按 pdf_sha256 筛选返回正确行数
# ---------------------------------------------------------------------------


def test_filter_by_pdf_sha256_returns_only_matching(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    target = "a" * 64
    other = "b" * 64
    for _ in range(3):
        al.append(_make_entry(pdf_sha256=target))
    for _ in range(2):
        al.append(_make_entry(pdf_sha256=other))

    out = export_entries(tmp_path, pdf_sha256=target, fmt="csv")
    reader = csv.DictReader(io.StringIO(out))
    rows = list(reader)
    assert len(rows) == 3
    assert {r["pdf_sha256"] for r in rows} == {target}


# ---------------------------------------------------------------------------
# (b) 按 since / until 窗口筛选正确
# ---------------------------------------------------------------------------


def test_filter_by_since_until_window(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    # 三条不同 apply_ts
    al.append(_make_entry(pdf_sha256="c" * 64, apply_ts="2026-01-10T09:00:00+00:00"))
    al.append(_make_entry(pdf_sha256="c" * 64, apply_ts="2026-02-15T09:00:00+00:00"))
    al.append(_make_entry(pdf_sha256="c" * 64, apply_ts="2026-03-20T09:00:00+00:00"))

    since = datetime(2026, 2, 1, tzinfo=timezone.utc)
    until = datetime(2026, 2, 28, 23, 59, 59, tzinfo=timezone.utc)
    out = export_entries(tmp_path, since=since, until=until, fmt="csv")
    reader = csv.DictReader(io.StringIO(out))
    rows = list(reader)
    assert len(rows) == 1
    assert rows[0]["apply_ts"] == "2026-02-15T09:00:00+00:00"


# ---------------------------------------------------------------------------
# (c) csv 格式含表头
# ---------------------------------------------------------------------------


def test_csv_format_includes_header_and_columns(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    al.append(_make_entry(pdf_sha256="d" * 64))

    out = export_entries(tmp_path, fmt="csv")
    lines = out.splitlines()
    # 第一行是表头
    assert lines[0].startswith("pdf_sha256,")
    # 13 个 _TOP_LEVEL_FIELDS
    assert len(lines[0].split(",")) == 13
    # 表头列名在 docstring/audit_log 已固定
    assert "template_id" in lines[0]
    assert "apply_ts" in lines[0]
    assert "model_calls" in lines[0]
    # 第二行是数据
    assert len(lines) == 2


def test_csv_empty_result_returns_header_only(tmp_path: Path) -> None:
    out = export_entries(tmp_path, fmt="csv")
    lines = out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("pdf_sha256,")


# ---------------------------------------------------------------------------
# (d) jsonl 格式每行一合法 JSON
# ---------------------------------------------------------------------------


def test_jsonl_format_one_json_per_line(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    al.append(_make_entry(pdf_sha256="e" * 64, clause_count=7))
    al.append(_make_entry(pdf_sha256="f" * 64, clause_count=9))

    out = export_entries(tmp_path, fmt="jsonl")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 2
    parsed = [json.loads(ln) for ln in lines]
    assert parsed[0]["clause_count"] == 7
    assert parsed[1]["clause_count"] == 9
    # 顶层字段键集合与 _TOP_LEVEL_FIELDS 一致
    assert set(parsed[0].keys()) == set(
        (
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
    )


def test_jsonl_empty_result_returns_empty_string(tmp_path: Path) -> None:
    out = export_entries(tmp_path, fmt="jsonl")
    assert out == ""


# ---------------------------------------------------------------------------
# (e) 时间窗口边界 inclusive
# ---------------------------------------------------------------------------


def test_window_inclusive_boundaries(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    # 边界：since 命中 / until 命中 / 中间 / 边界外
    al.append(_make_entry(pdf_sha256="g" * 64, apply_ts="2026-04-01T00:00:00+00:00"))
    al.append(_make_entry(pdf_sha256="g" * 64, apply_ts="2026-04-15T12:00:00+00:00"))
    al.append(_make_entry(pdf_sha256="g" * 64, apply_ts="2026-04-30T23:59:59+00:00"))
    al.append(_make_entry(pdf_sha256="g" * 64, apply_ts="2026-05-01T00:00:00+00:00"))

    since = datetime(2026, 4, 1, tzinfo=timezone.utc)
    until = datetime(2026, 4, 30, 23, 59, 59, tzinfo=timezone.utc)
    out = export_entries(tmp_path, since=since, until=until, fmt="jsonl")
    parsed = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    # 4 月 1 号、15 号、30 号三条应被纳入（含端点）；5 月 1 号排除
    assert len(parsed) == 3
    assert {r["apply_ts"] for r in parsed} == {
        "2026-04-01T00:00:00+00:00",
        "2026-04-15T12:00:00+00:00",
        "2026-04-30T23:59:59+00:00",
    }


# ---------------------------------------------------------------------------
# 额外：fmt 非法 / since>until / 跨月文件扫描 / 无时间戳的 entry
# ---------------------------------------------------------------------------


def test_invalid_fmt_raises_value_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="fmt 必须为"):
        export_entries(tmp_path, fmt="xlsx")


def test_since_after_until_raises_value_error(tmp_path: Path) -> None:
    since = datetime(2026, 5, 1, tzinfo=timezone.utc)
    until = datetime(2026, 4, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="since 必须早于"):
        export_entries(tmp_path, since=since, until=until)


def test_scan_across_multiple_month_files(tmp_path: Path) -> None:
    """通过注入 clock 让 append 写到不同月份的文件，验证 exporter 跨月扫。"""
    from med_policy_parser.audit.audit_log import AuditLogger as _AL

    base_clock = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)

    def clock_month(month: int):
        return base_clock.replace(month=month)

    for m, sha in [(1, "1" * 64), (2, "2" * 64), (3, "3" * 64)]:
        al = _AL(log_dir=tmp_path, clock=lambda m=m: clock_month(m), auto_rotate_on_init=False)
        al.append(_make_entry(pdf_sha256=sha))

    out = export_entries(tmp_path, fmt="csv")
    reader = csv.DictReader(io.StringIO(out))
    rows = list(reader)
    assert len(rows) == 3
    assert {r["pdf_sha256"] for r in rows} == {"1" * 64, "2" * 64, "3" * 64}


def test_entry_without_timestamp_excluded_when_window_given(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    # apply_ts 与 confirm_ts 都空（模拟 model_call 之前的状态条目，理论不应出现，
    # 但容错：给时间窗口时必须排除，避免脏数据混进 export）
    al.append(
        _make_entry(
            pdf_sha256="h" * 64,
            apply_ts="",
            confirm_ts="",
        )
    )
    al.append(_make_entry(pdf_sha256="h" * 64, apply_ts="2026-04-15T00:00:00+00:00"))

    since = datetime(2026, 4, 1, tzinfo=timezone.utc)
    until = datetime(2026, 4, 30, tzinfo=timezone.utc)
    out = export_entries(tmp_path, since=since, until=until, fmt="jsonl")
    parsed = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    # 仅 4 月那条进窗口；空时间戳那条被排除
    assert len(parsed) == 1
    assert parsed[0]["apply_ts"] == "2026-04-15T00:00:00+00:00"
