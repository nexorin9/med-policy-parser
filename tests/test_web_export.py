"""``GET /api/policies/{pdf_sha256}/export`` 审计导出端点测试。

覆盖 5 个场景：

  a) format=csv → 200 + text/csv + 表头 + 数据行
  b) format=jsonl → 200 + application/x-ndjson + 每行一合法 JSON
  c) format 缺省 → 200 + text/csv（默认行为）
  d) format=xlsx → 400 INVALID_FORMAT
  e) pdf_sha256 失效（malformed / not-in-audit）→ 404 UNKNOWN_POLICY

实现策略：

  * 走 FastAPI TestClient + monkeypatch env（与 test_web_upload / test_web_confirm
    / test_web_sql_preview 一致）；HIS 走 SQLite stub；audit 写到 tmp_path/audit。
  * 直接往 ``tmp_path/audit/audit_log-2026-10.jsonl`` 写 13 字段 entry，调用
    ``export`` 端点；端点内部会再调 ``audit.exporter.export_entries``，与 T21
    实现的 exporter 完全相同——本测试是「端到端一致性」回归。
  * 所有 entry 用 ``AuditLogger.append`` 落盘，**不**直接拼接 jsonl 字符串，
    保证测试不耦合写入侧的字段顺序/列宽等隐含约定。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from med_policy_parser.audit import AuditLogger
from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import reset_event_bus


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    """与 test_web_upload / test_web_confirm / test_web_sql_preview 同套 fixture。"""
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub-model.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test-no-real-call")
    monkeypatch.setenv("MODEL_NAME", "stub-model")
    monkeypatch.setenv("HIS_DB_URL", f"sqlite:///{tmp_path}/his_stub.db")
    monkeypatch.setenv("HIS_DB_USER", "stub")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub")
    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))
    monkeypatch.setenv("AUDIT_LOG_DIR", str(tmp_path / "audit"))
    reset_event_bus()
    app = create_app()
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# 工具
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


def _seed_audit(
    audit_dir: Path,
    pdf_sha256: str,
    *,
    n: int = 2,
    result: str = "applied",
) -> None:
    """通过 AuditLogger 落 ``n`` 条 entry（同一 pdf_sha256）。"""
    audit_dir.mkdir(parents=True, exist_ok=True)
    al = AuditLogger(log_dir=audit_dir)
    for i in range(n):
        al.append(
            _make_entry(
                pdf_sha256=pdf_sha256,
                result=result,
                clause_count=10 + i,
                mapping_count=7 + i,
                apply_ts=f"2026-01-1{i + 1}T09:00:00+00:00",
            )
        )


# ---------------------------------------------------------------------------
# a) format=csv → 200 + text/csv + 表头 + 数据行
# ---------------------------------------------------------------------------


def test_export_csv_returns_header_and_data(
    client: TestClient, tmp_path: Path
) -> None:
    """format=csv → 200 + Content-Type 含 text/csv + body 以 ``pdf_sha256,`` 起头。"""
    audit_dir = tmp_path / "audit"
    pdf_sha = "a" * 64
    _seed_audit(audit_dir, pdf_sha, n=2)

    resp = client.get(f"/api/policies/{pdf_sha}/export?format=csv")
    assert resp.status_code == 200, resp.text

    # Content-Type
    ctype = resp.headers.get("content-type", "")
    assert "text/csv" in ctype
    # Content-Disposition：attachment + 文件名含 sha 前 8 位 + csv 后缀
    cdisp = resp.headers.get("content-disposition", "")
    assert "attachment" in cdisp
    assert pdf_sha[:8] in cdisp
    assert cdisp.endswith('.csv"')

    body = resp.text
    # 表头
    lines = body.splitlines()
    assert lines[0].startswith("pdf_sha256,")
    assert "template_id" in lines[0]
    assert "apply_ts" in lines[0]
    assert "model_calls" in lines[0]
    # 13 列表头
    assert len(lines[0].split(",")) == 13
    # 数据行
    assert len(lines) == 3  # 表头 + 2 条数据
    # 用 csv.DictReader 反向验证数据可被解析
    reader = csv.DictReader(io.StringIO(body))
    rows = list(reader)
    assert len(rows) == 2
    assert {r["pdf_sha256"] for r in rows} == {pdf_sha}
    assert {r["result"] for r in rows} == {"applied"}
    # clause_count 自增
    assert rows[0]["clause_count"] == "10"
    assert rows[1]["clause_count"] == "11"


# ---------------------------------------------------------------------------
# b) format=jsonl → 200 + application/x-ndjson + 每行一合法 JSON
# ---------------------------------------------------------------------------


def test_export_jsonl_returns_one_json_per_line(
    client: TestClient, tmp_path: Path
) -> None:
    """format=jsonl → 200 + Content-Type 含 application/x-ndjson + 每行 JSON。"""
    audit_dir = tmp_path / "audit"
    pdf_sha = "b" * 64
    _seed_audit(audit_dir, pdf_sha, n=2)

    resp = client.get(f"/api/policies/{pdf_sha}/export?format=jsonl")
    assert resp.status_code == 200, resp.text

    ctype = resp.headers.get("content-type", "")
    assert "application/x-ndjson" in ctype

    cdisp = resp.headers.get("content-disposition", "")
    assert "attachment" in cdisp
    assert cdisp.endswith('.jsonl"')

    body = resp.text
    lines = [ln for ln in body.splitlines() if ln.strip()]
    assert len(lines) == 2
    # 每行都是合法 JSON
    parsed = [json.loads(ln) for ln in lines]
    assert all(isinstance(p, dict) for p in parsed)
    # 字段集与 13 列契约一致
    expected_fields = {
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
    }
    assert set(parsed[0].keys()) == expected_fields
    assert {p["pdf_sha256"] for p in parsed} == {pdf_sha}


# ---------------------------------------------------------------------------
# c) format 缺省 → 200 + text/csv（默认 csv）
# ---------------------------------------------------------------------------


def test_export_default_format_is_csv(
    client: TestClient, tmp_path: Path
) -> None:
    """format query 缺省时，Content-Type 走 csv 分支。"""
    audit_dir = tmp_path / "audit"
    pdf_sha = "c" * 64
    _seed_audit(audit_dir, pdf_sha, n=1)

    resp = client.get(f"/api/policies/{pdf_sha}/export")
    assert resp.status_code == 200, resp.text
    assert "text/csv" in resp.headers.get("content-type", "")
    assert resp.headers.get("content-disposition", "").endswith('.csv"')


# ---------------------------------------------------------------------------
# d) format=xlsx → 400 INVALID_FORMAT
# ---------------------------------------------------------------------------


def test_export_invalid_format_returns_400(
    client: TestClient, tmp_path: Path
) -> None:
    """format=xlsx 不在允许集合 → 400 INVALID_FORMAT。"""
    audit_dir = tmp_path / "audit"
    pdf_sha = "d" * 64
    _seed_audit(audit_dir, pdf_sha, n=1)

    resp = client.get(f"/api/policies/{pdf_sha}/export?format=xlsx")
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_FORMAT"
    assert detail["context"]["format"] == "xlsx"
    assert "csv" in detail["context"]["allowed"]
    assert "jsonl" in detail["context"]["allowed"]


def test_export_empty_format_returns_400(
    client: TestClient, tmp_path: Path
) -> None:
    """format=（空串）也视作非法 → 400 INVALID_FORMAT。"""
    audit_dir = tmp_path / "audit"
    pdf_sha = "e" * 64
    _seed_audit(audit_dir, pdf_sha, n=1)

    resp = client.get(f"/api/policies/{pdf_sha}/export?format=")
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_FORMAT"


# ---------------------------------------------------------------------------
# e) pdf_sha256 失效 → 404
# ---------------------------------------------------------------------------


def test_export_malformed_pdf_sha256_returns_404(
    client: TestClient,
) -> None:
    """格式非 64hex → 404 UNKNOWN_POLICY。"""
    resp = client.get("/api/policies/not-a-sha256/export?format=csv")
    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_POLICY"


def test_export_unknown_pdf_sha256_returns_404(
    client: TestClient,
) -> None:
    """64hex 合法但审计中查无 → 404 UNKNOWN_POLICY。"""
    pdf_sha = "f" * 64
    resp = client.get(f"/api/policies/{pdf_sha}/export?format=csv")
    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_POLICY"
    assert detail["context"]["pdf_sha256"] == pdf_sha


# ---------------------------------------------------------------------------
# f) bonus：format 校验**先于**sha 校验（错误信息更精准）
# ---------------------------------------------------------------------------


def test_export_invalid_format_takes_precedence_over_sha_check(
    client: TestClient,
) -> None:
    """即便 pdf_sha256 也失效，400 INVALID_FORMAT 仍先返回（更精准）。"""
    resp = client.get("/api/policies/not-a-sha256/export?format=xlsx")
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_FORMAT"
