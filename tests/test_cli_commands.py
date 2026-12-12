"""CLI 4 子命令测试（对应 task.json #29）。

覆盖：

- a) ``healthcheck`` 命中 200 → 退出 0
- b) ``healthcheck`` 拒绝连接 → 退出 1
- c) ``doctor`` 写 ``reports/template_health.json`` 且必含
       ``current_dict_version`` / ``current_template_version`` /
       ``current_grouper_version`` / ``is_in_sync`` / ``diffs`` 五字段
- d) ``doctor`` 在三方 frontmatter 版本一致时 ``is_in_sync=True``；
       冲突时 ``is_in_sync=False`` 并在 diffs 含 DIVERGENT 记录
- e) ``export`` 调 ``audit.exporter.export_entries`` 写文件成功
       （CSV 表头正确；JSONL 输出首行可解析）
- f) ``replay`` 参数错（短 sha256）→ 退出 2
- g) ``main`` 入口 ``argparse`` 走通，缺子命令时退出 2
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from med_policy_parser.audit import AuditLogger
from med_policy_parser.cli import (
    cmd_doctor,
    cmd_export,
    cmd_healthcheck,
    cmd_replay,
    main,
)
from med_policy_parser.cli.commands import (
    EXIT_ARG_ERROR,
    EXIT_HEALTH_FAIL,
    EXIT_OK,
    _build_parser,
)


# ---------------------------------------------------------------------------
# (a) healthcheck — 服务在线
# ---------------------------------------------------------------------------


def _make_args(**kw):
    """构造一个 Namespace，默认带齐全部子命令可能用到的字段，避免 AttributeError。"""
    from argparse import Namespace

    base = {
        # healthcheck
        "url": "http://127.0.0.1:8765/api/health",
        "timeout": 1.0,
        # replay
        "pdf_sha256": "0" * 64,
        "audit_dir": "audit",
        "pdf": None,
        "template_id": "catalog_adjustment",
        # doctor
        "project_root": ".",
        "dict_dir": None,
        "groupers_dir": None,
        "reports_dir": "reports",
        # export
        "log_dir": "audit",
        "since": None,
        "until": None,
        "format": "csv",
        "output": "out.csv",
    }
    base.update(kw)
    return Namespace(**base)


def test_healthcheck_ok_returns_zero(monkeypatch):
    """``/api/health`` 返回 200 + JSON 时，cmd_healthcheck 退出 0。"""
    fake_body = json.dumps({"status": "ok", "service": "med-policy-parser"})

    class FakeResp:
        def __init__(self):
            self.status = 200

        def read(self):
            return fake_body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    captured = io.StringIO()
    with mock.patch("urllib.request.urlopen", return_value=FakeResp()):
        with redirect_stdout(captured):
            code = cmd_healthcheck(_make_args())
    assert code == EXIT_OK
    assert "OK" in captured.getvalue()
    assert "ok" in captured.getvalue()


# ---------------------------------------------------------------------------
# (b) healthcheck — 服务离线
# ---------------------------------------------------------------------------


def test_healthcheck_offline_returns_one(monkeypatch):
    """目标端口无人监听时，退出 1 并把错误写到 stderr。"""

    def _boom(*a, **kw):
        raise ConnectionError("connection refused")

    err = io.StringIO()
    with mock.patch("urllib.request.urlopen", side_effect=_boom):
        with redirect_stdout(io.StringIO()):  # 抑制 stdout
            with __import__("contextlib").redirect_stderr(err):
                code = cmd_healthcheck(_make_args())
    assert code == EXIT_HEALTH_FAIL
    assert "FAIL" in err.getvalue()


# ---------------------------------------------------------------------------
# (c) doctor — 必含字段
# ---------------------------------------------------------------------------


def test_doctor_writes_template_health_json(tmp_path: Path):
    """doctor 在空 templates 目录上应仍生成 reports/template_health.json。"""
    # 构造：项目根 + 空 templates
    project_root = tmp_path / "proj"
    project_root.mkdir()
    (project_root / "templates").mkdir()
    # dict / groupers 走默认 ../domain/{dictionaries,groupers}，不存在也没事
    args = _make_args(
        project_root=str(project_root),
        dict_dir=str(tmp_path / "no_dict"),
        groupers_dir=str(tmp_path / "no_groupers"),
        reports_dir=str(tmp_path / "reports"),
    )
    captured = io.StringIO()
    with redirect_stdout(captured):
        code = cmd_doctor(args)
    assert code == EXIT_OK

    out_path = tmp_path / "reports" / "template_health.json"
    assert out_path.exists()
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    # 必含字段（任务明确要求）
    for key in (
        "current_dict_version",
        "current_template_version",
        "current_grouper_version",
        "is_in_sync",
        "diffs",
    ):
        assert key in payload
    # 三处都没数据 → is_in_sync=False，diffs 含 MISSING
    assert payload["is_in_sync"] is False
    missings = [d for d in payload["diffs"] if d.get("action") == "MISSING"]
    assert len(missings) >= 3


# ---------------------------------------------------------------------------
# (d) doctor — 三方版本一致 → is_in_sync=True
# ---------------------------------------------------------------------------


def _write_template_file(path: Path, version: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nversion: {version}\nkind: template\n---\n# body\n",
        encoding="utf-8",
    )


def test_doctor_in_sync_when_all_three_match(tmp_path: Path):
    """三方 frontmatter version 全部一致时 is_in_sync=True 且 diffs 空。"""
    project_root = tmp_path / "proj"
    project_root.mkdir()
    (project_root / "templates").mkdir()
    _write_template_file(project_root / "templates" / "t1.md", "2026-v1")
    dict_dir = tmp_path / "domain" / "dictionaries"
    groupers_dir = tmp_path / "domain" / "groupers"
    _write_template_file(dict_dir / "d1.md", "2026-v1")
    _write_template_file(groupers_dir / "g1.md", "2026-v1")

    args = _make_args(
        project_root=str(project_root),
        dict_dir=str(dict_dir),
        groupers_dir=str(groupers_dir),
        reports_dir=str(tmp_path / "reports"),
    )
    with redirect_stdout(io.StringIO()):
        code = cmd_doctor(args)
    assert code == EXIT_OK
    payload = json.loads(
        (tmp_path / "reports" / "template_health.json").read_text(encoding="utf-8")
    )
    assert payload["is_in_sync"] is True
    assert payload["current_template_version"] == "2026-v1"
    assert payload["current_dict_version"] == "2026-v1"
    assert payload["current_grouper_version"] == "2026-v1"
    assert payload["diffs"] == []


def test_doctor_divergent_when_template_mismatch(tmp_path: Path):
    """三方版本两两不一致 → is_in_sync=False，diffs 含 DIVERGENT。"""
    project_root = tmp_path / "proj"
    project_root.mkdir()
    (project_root / "templates").mkdir()
    _write_template_file(project_root / "templates" / "t1.md", "2026-v1")
    _write_template_file(project_root / "templates" / "t2.md", "2026-v2")
    dict_dir = tmp_path / "domain" / "dictionaries"
    groupers_dir = tmp_path / "domain" / "groupers"
    _write_template_file(dict_dir / "d1.md", "2026-v1")
    _write_template_file(groupers_dir / "g1.md", "2026-v1")

    args = _make_args(
        project_root=str(project_root),
        dict_dir=str(dict_dir),
        groupers_dir=str(groupers_dir),
        reports_dir=str(tmp_path / "reports"),
    )
    with redirect_stdout(io.StringIO()):
        code = cmd_doctor(args)
    assert code == EXIT_OK
    payload = json.loads(
        (tmp_path / "reports" / "template_health.json").read_text(encoding="utf-8")
    )
    assert payload["is_in_sync"] is False
    divergent = [d for d in payload["diffs"] if d.get("action") == "DIVERGENT"]
    assert divergent, "templates 版本冲突应至少有一条 DIVERGENT 记录"


# ---------------------------------------------------------------------------
# (e) export — 与 audit.exporter.export_entries 口径一致
# ---------------------------------------------------------------------------


def _make_entry(pdf_sha256: str, result: str = "applied", apply_ts: str = "2026-03-15T09:00:00+00:00"):
    return {
        "pdf_sha256": pdf_sha256,
        "template_id": "settlement_field",
        "template_version": "v2026-03",
        "policy_type": "apply",
        "effective_date": "2026-03-01",
        "clause_count": 5,
        "mapping_count": 3,
        "confirm_user": "li_lead",
        "confirm_ts": "2026-03-15T08:00:00+00:00",
        "apply_ts": apply_ts,
        "result": result,
        "failed_reason": "",
        "model_calls": [],
    }


def test_export_writes_csv_file(tmp_path: Path):
    """export csv 写出含表头 + 数据行的可读 CSV。"""
    audit_dir = tmp_path / "audit"
    log = AuditLogger(log_dir=audit_dir)
    log.append(_make_entry("a" * 64))
    log.append(_make_entry("b" * 64, result="failed", apply_ts="2026-03-15T10:00:00+00:00"))

    out_path = tmp_path / "out.csv"
    args = _make_args(
        log_dir=str(audit_dir),
        pdf_sha256=None,
        since=None,
        until=None,
        format="csv",
        output=str(out_path),
    )
    with redirect_stdout(io.StringIO()):
        code = cmd_export(args)
    assert code == EXIT_OK
    assert out_path.exists()
    text = out_path.read_text(encoding="utf-8")
    # 表头：必须包含 pdf_sha256、result 等关键列
    assert "pdf_sha256" in text.splitlines()[0]
    assert "result" in text.splitlines()[0]
    # 两行数据
    rows = [r for r in text.splitlines() if r.strip()]
    assert len(rows) == 3  # 1 header + 2 data


def test_export_writes_jsonl_file(tmp_path: Path):
    """export jsonl 写出每行一合法 JSON。"""
    audit_dir = tmp_path / "audit"
    log = AuditLogger(log_dir=audit_dir)
    log.append(_make_entry("a" * 64))

    out_path = tmp_path / "out.jsonl"
    args = _make_args(
        log_dir=str(audit_dir),
        pdf_sha256=None,
        since=None,
        until=None,
        format="jsonl",
        output=str(out_path),
    )
    with redirect_stdout(io.StringIO()):
        code = cmd_export(args)
    assert code == EXIT_OK
    text = out_path.read_text(encoding="utf-8").strip()
    assert text, "JSONL 不应为空"
    first = json.loads(text.splitlines()[0])
    assert first["pdf_sha256"] == "a" * 64


def test_export_filters_by_pdf_sha256(tmp_path: Path):
    """export 按 pdf_sha256 精确匹配，b 不应出现在结果中。"""
    audit_dir = tmp_path / "audit"
    log = AuditLogger(log_dir=audit_dir)
    log.append(_make_entry("a" * 64))
    log.append(_make_entry("b" * 64, apply_ts="2026-03-15T10:00:00+00:00"))

    out_path = tmp_path / "out.csv"
    args = _make_args(
        log_dir=str(audit_dir),
        pdf_sha256="a" * 64,
        since=None,
        until=None,
        format="csv",
        output=str(out_path),
    )
    with redirect_stdout(io.StringIO()):
        code = cmd_export(args)
    assert code == EXIT_OK
    text = out_path.read_text(encoding="utf-8")
    assert "a" * 64 in text
    assert "b" * 64 not in text


# ---------------------------------------------------------------------------
# (f) replay — 参数错
# ---------------------------------------------------------------------------


def test_replay_rejects_short_sha256(tmp_path: Path):
    """短 sha256 → 退出 2（参数错）。"""
    err = io.StringIO()
    with redirect_stdout(io.StringIO()):
        with __import__("contextlib").redirect_stderr(err):
            code = cmd_replay(_make_args(pdf_sha256="abc", audit_dir=str(tmp_path)))
    assert code == EXIT_ARG_ERROR
    assert "FAIL" in err.getvalue()


def test_replay_unknown_pdf_returns_zero_with_unknown_status(tmp_path: Path):
    """64 位 sha256 但 audit_dir 没记录 → 退出 0，latest_status=unknown。"""
    captured = io.StringIO()
    with redirect_stdout(captured):
        code = cmd_replay(
            _make_args(pdf_sha256="0" * 64, audit_dir=str(tmp_path / "no_audit"))
        )
    assert code == EXIT_OK
    payload = json.loads(captured.getvalue())
    assert payload["latest_status"] == "unknown"
    assert payload["audit_records"] == 0
    assert payload["skipped"] is False


# ---------------------------------------------------------------------------
# (g) argparse 入口
# ---------------------------------------------------------------------------


def test_argparse_no_subcommand_exits_two(capsys):
    """无子命令应被 argparse 拒绝（dest=required=True）。"""
    with pytest.raises(SystemExit) as excinfo:
        _build_parser().parse_args([])
    assert excinfo.value.code == 2


def test_main_dispatch_to_healthcheck_with_mock(monkeypatch):
    """``main(['healthcheck'])`` 走 healthcheck 子命令并返回退出码。"""

    class FakeResp:
        status = 200

        def read(self):
            return json.dumps({"status": "ok"}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    with mock.patch("urllib.request.urlopen", return_value=FakeResp()):
        with redirect_stdout(io.StringIO()):
            code = main(["healthcheck", "--url", "http://127.0.0.1:8765/api/health"])
    assert code == EXIT_OK


def test_main_dispatch_to_doctor(tmp_path: Path):
    """``main(['doctor', ...])`` 写 reports/template_health.json。"""
    project_root = tmp_path / "proj"
    project_root.mkdir()
    (project_root / "templates").mkdir()
    with redirect_stdout(io.StringIO()):
        code = main(
            [
                "doctor",
                "--project-root",
                str(project_root),
                "--dict-dir",
                str(tmp_path / "no_dict"),
                "--groupers-dir",
                str(tmp_path / "no_groupers"),
                "--reports-dir",
                str(tmp_path / "reports"),
            ]
        )
    assert code == EXIT_OK
    assert (tmp_path / "reports" / "template_health.json").exists()
