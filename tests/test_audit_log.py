"""审计 audit_log.py 的测试。

覆盖（与 task.json 第 20 条 steps 一一对应）：
    a) append 3 条 entry，文件含 3 行 JSON
    b) 月切分：跨 2 月调用 append 各 1 次，文件按月分
    c) 模型调用元数据序列化进 model_calls
    d) 24 月归档接口 rotate_old_files(dry_run=False) 把超期文件 mv 到 audit/archive/
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from med_policy_parser.audit import (
    AuditLogger,
    default_window_check,
    month_for_file,
)
from med_policy_parser.audit.audit_log import FILENAME_PATTERN
from med_policy_parser.errors import FieldContractViolationError


# ---------------------------------------------------------------------------
# 工具：固定时钟（用于跨月测试）
# ---------------------------------------------------------------------------


def _fixed_clock(months_from_now: int = 0):
    """返回一个固定 UTC 时刻的 callable。"""
    base = datetime(2026, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    if months_from_now:
        # 简单按月加；不处理月末特殊日（audit 只看月份）
        total = base.year * 12 + (base.month - 1) + months_from_now
        year, m0 = divmod(total, 12)
        base = base.replace(year=year, month=m0 + 1)
    return base


# ---------------------------------------------------------------------------
# (a) append 3 条 entry，文件含 3 行 JSON
# ---------------------------------------------------------------------------


def test_append_three_entries_writes_three_jsonl_lines(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    for i in range(3):
        al.append(
            {
                "pdf_sha256": f"sha-{i:064d}",
                "template_id": "settlement_field",
                "template_version": "v2026-01",
                "policy_type": "apply",
                "effective_date": "2026-01-01",
                "clause_count": 12 + i,
                "mapping_count": 3,
                "confirm_user": "li_lead",
                "confirm_ts": "2026-01-15T08:00:00+00:00",
                "apply_ts": "2026-01-15T09:00:00+00:00",
                "result": "applied",
                "failed_reason": "",
                "model_calls": [],
            }
        )

    files = list(tmp_path.glob("audit_log-*.jsonl"))
    assert len(files) == 1, f"expected 1 file, got {files}"
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    for i, line in enumerate(lines):
        rec = json.loads(line)
        assert rec["pdf_sha256"] == f"sha-{i:064d}"
        assert rec["result"] == "applied"
        assert rec["clause_count"] == 12 + i


# ---------------------------------------------------------------------------
# (b) 月切分：跨 2 月调用 append 各 1 次，文件按月分
# ---------------------------------------------------------------------------


def test_append_routes_to_correct_month_file(tmp_path: Path) -> None:
    jan = _fixed_clock(0)  # 2026-01
    feb = _fixed_clock(1)  # 2026-02

    # 1) 一月份 append 一条
    al_jan = AuditLogger(log_dir=tmp_path, clock=lambda: jan)
    al_jan.append(
        {
            "pdf_sha256": "a" * 64,
            "template_id": "settlement_field",
            "template_version": "v2026-01",
            "policy_type": "apply",
            "effective_date": "2026-01-01",
            "clause_count": 1,
            "mapping_count": 1,
            "confirm_user": "u1",
            "confirm_ts": "2026-01-15T08:00:00+00:00",
            "apply_ts": "2026-01-15T09:00:00+00:00",
            "result": "applied",
            "failed_reason": "",
            "model_calls": [],
        }
    )

    # 2) 切到二月份再 append 一条（用新实例或同实例换 clock 都可）
    al_feb = AuditLogger(log_dir=tmp_path, clock=lambda: feb)
    al_feb.append(
        {
            "pdf_sha256": "b" * 64,
            "template_id": "settlement_field",
            "template_version": "v2026-02",
            "policy_type": "apply",
            "effective_date": "2026-02-01",
            "clause_count": 2,
            "mapping_count": 2,
            "confirm_user": "u2",
            "confirm_ts": "2026-02-15T08:00:00+00:00",
            "apply_ts": "2026-02-15T09:00:00+00:00",
            "result": "applied",
            "failed_reason": "",
            "model_calls": [],
        }
    )

    jan_file = tmp_path / "audit_log-2026-01.jsonl"
    feb_file = tmp_path / "audit_log-2026-02.jsonl"
    assert jan_file.exists(), f"missing {jan_file}"
    assert feb_file.exists(), f"missing {feb_file}"

    # 各文件 1 行；不混
    jan_lines = jan_file.read_text(encoding="utf-8").splitlines()
    feb_lines = feb_file.read_text(encoding="utf-8").splitlines()
    assert len(jan_lines) == 1
    assert len(feb_lines) == 1
    assert json.loads(jan_lines[0])["pdf_sha256"] == "a" * 64
    assert json.loads(feb_lines[0])["pdf_sha256"] == "b" * 64

    # month_for_file 纯函数也覆盖了
    assert month_for_file(jan_file) == (2026, 1)
    assert month_for_file(feb_file) == (2026, 2)
    assert month_for_file("not-audit.log") is None


# ---------------------------------------------------------------------------
# (c) 模型调用元数据序列化进 model_calls
# ---------------------------------------------------------------------------


def test_log_model_call_writes_metadata_in_model_calls(tmp_path: Path) -> None:
    al = AuditLogger(
        log_dir=tmp_path,
        clock=lambda: _fixed_clock(0),
        auto_rotate_on_init=False,
    )
    al.log_model_call(
        policy_id="P-2026-0001",
        pdf_sha256="c" * 64,
        template_id="violation_negative",
        template_version="v2026-03",
        model_id="gpt-4o-mini",
        prompt_tokens=512,
        completion_tokens=128,
        latency_ms=842,
        result_schema_ok=True,
    )

    files = list(tmp_path.glob("audit_log-*.jsonl"))
    assert len(files) == 1
    line = files[0].read_text(encoding="utf-8").splitlines()[0]
    rec = json.loads(line)
    assert rec["result"] == "model_call"
    assert isinstance(rec["model_calls"], list)
    assert len(rec["model_calls"]) == 1
    call = rec["model_calls"][0]
    assert call["model_id"] == "gpt-4o-mini"
    assert call["prompt_tokens"] == 512
    assert call["completion_tokens"] == 128
    assert call["latency_ms"] == 842
    assert call["result_schema_ok"] is True
    assert call["policy_id"] == "P-2026-0001"
    assert call["ts"].startswith("2026-01-15T10:30:00")  # 固定时钟


def test_log_apply_records_failed_reason_on_failure(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    al.log_apply(
        policy_id="P-2026-0002",
        pdf_sha256="d" * 64,
        template_id="catalog_adjustment",
        template_version="v2026-04",
        apply_ts="2026-01-15T11:00:00+00:00",
        result="failed",
        failed_reason="HIS_WRITE_FAILED: ORA-02291 integrity",
    )
    rec = json.loads(
        list(tmp_path.glob("audit_log-*.jsonl"))[0]
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert rec["result"] == "failed"
    assert "HIS_WRITE_FAILED" in rec["failed_reason"]


def test_log_apply_rejects_missing_failed_reason(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    with pytest.raises(FieldContractViolationError):
        al.log_apply(
            policy_id="P-2026-0003",
            pdf_sha256="e" * 64,
            template_id="settlement_field",
            template_version="v2026-01",
            apply_ts="2026-01-15T12:00:00+00:00",
            result="failed",
            failed_reason="",  # 缺失
        )


def test_append_rejects_unknown_top_level_field(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)
    with pytest.raises(FieldContractViolationError):
        al.append(
            {
                "pdf_sha256": "f" * 64,
                "template_id": "x",
                "template_version": "v1",
                "policy_type": "apply",
                "effective_date": "",
                "clause_count": 0,
                "mapping_count": 0,
                "confirm_user": "",
                "confirm_ts": "",
                "apply_ts": "",
                "result": "applied",
                "failed_reason": "",
                "model_calls": [],
                "sneaky_field": "leak",  # 未声明字段
            }
        )


# ---------------------------------------------------------------------------
# (d) 24 月归档：rotate_old_files(dry_run=False) 把超期文件 mv 到 archive/
# ---------------------------------------------------------------------------


def _seed_files(log_dir: Path, months: list[tuple[int, int]]) -> list[Path]:
    paths: list[Path] = []
    for y, m in months:
        p = log_dir / f"audit_log-{y:04d}-{m:02d}.jsonl"
        p.write_text('{"x":1}\n', encoding="utf-8")
        paths.append(p)
    return paths


def test_rotate_old_files_moves_24month_old_to_archive(tmp_path: Path) -> None:
    # 1) 在 log_dir 放 4 个月份：2024-01 / 2024-06 / 2025-12 / 2026-01
    seeded = _seed_files(tmp_path, [(2024, 1), (2024, 6), (2025, 12), (2026, 1)])

    # 2) 当前时钟 = 2026-01：24 月窗口意味着 2024-01 (差 24 月) 与 2024-06
    #    (差 19 月) 之中，**仅 2024-01 算超期**（差 ≥ 24）。
    al = AuditLogger(
        log_dir=tmp_path,
        clock=lambda: _fixed_clock(0),
        auto_rotate_on_init=False,
    )
    moved = al.rotate_old_files(retention_months=24, dry_run=False)

    archive = tmp_path / "archive"
    assert archive.exists()
    archived_names = {p.name for p in moved}
    assert "audit_log-2024-01.jsonl" in archived_names
    assert "audit_log-2024-06.jsonl" not in archived_names
    assert "audit_log-2025-12.jsonl" not in archived_names
    assert "audit_log-2026-01.jsonl" not in archived_names

    # 原位置 2024-01.jsonl 已 mv；其余仍在
    assert not (tmp_path / "audit_log-2024-01.jsonl").exists()
    assert (tmp_path / "audit_log-2024-06.jsonl").exists()
    assert (tmp_path / "audit_log-2025-12.jsonl").exists()
    assert (tmp_path / "audit_log-2026-01.jsonl").exists()

    # archive 目录只放了 2024-01
    assert (archive / "audit_log-2024-01.jsonl").exists()
    # 内容保留
    assert (archive / "audit_log-2024-01.jsonl").read_text(encoding="utf-8") == '{"x":1}\n'


def test_rotate_old_files_dry_run_does_not_move(tmp_path: Path) -> None:
    _seed_files(tmp_path, [(2023, 6)])
    al = AuditLogger(
        log_dir=tmp_path,
        clock=lambda: _fixed_clock(0),
        auto_rotate_on_init=False,
    )
    moved = al.rotate_old_files(retention_months=24, dry_run=True)
    assert len(moved) == 1
    assert moved[0].name == "audit_log-2023-06.jsonl"
    # 原位置仍在；archive 目录未创建
    assert (tmp_path / "audit_log-2023-06.jsonl").exists()
    assert not (tmp_path / "archive").exists()


def test_default_window_check_pure(tmp_path: Path) -> None:
    # reference=2026-01
    assert default_window_check((2024, 1), reference=(2026, 1)) is True  # 差 24
    assert default_window_check((2024, 2), reference=(2026, 1)) is False  # 差 23
    assert default_window_check((2026, 1), reference=(2026, 1)) is False  # 同月
    # 极端：reference=2024-06，target=2024-01，差 5 月 < 24
    assert default_window_check((2024, 1), reference=(2024, 6)) is False
    # 跨年
    assert default_window_check((2023, 12), reference=(2026, 1)) is True  # 差 25


def test_filename_pattern_matches_only_audit_files() -> None:
    assert FILENAME_PATTERN.match("audit_log-2026-01.jsonl") is not None
    assert FILENAME_PATTERN.match("audit_log-2026-1.jsonl") is None  # 单位月不合规
    assert FILENAME_PATTERN.match("other-2026-01.jsonl") is None
    assert FILENAME_PATTERN.match("audit_log-2026-01.json") is None


# ---------------------------------------------------------------------------
# 线程安全（额外保险：append 并发不交叉写半行）
# ---------------------------------------------------------------------------


def test_append_is_thread_safe(tmp_path: Path) -> None:
    al = AuditLogger(log_dir=tmp_path)

    def worker(i: int) -> None:
        al.append(
            {
                "pdf_sha256": f"t{i:063d}",
                "template_id": "settlement_field",
                "template_version": "v2026-01",
                "policy_type": "apply",
                "effective_date": "",
                "clause_count": i,
                "mapping_count": 0,
                "confirm_user": "",
                "confirm_ts": "",
                "apply_ts": "",
                "result": "applied",
                "failed_reason": "",
                "model_calls": [],
            }
        )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    files = list(tmp_path.glob("audit_log-*.jsonl"))
    assert len(files) == 1
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    # 每行都是合法 JSON
    for line in lines:
        json.loads(line)
