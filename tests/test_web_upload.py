"""``POST /api/policies/upload`` 端点测试。

覆盖 5 个场景：

  a) 正常上传：200 + pdf_sha256 + state=awaiting_confirm + hit=False
  b) > 50MB：413 PDF_TOO_LARGE
  c) 同 PDF 重传：第二次 hit=True，pdf_sha256 一致
  d) 未知 template_id：400 UNKNOWN_TEMPLATE
  e) 非 PDF 字节：400 NOT_A_PDF

全部走 FastAPI TestClient + monkeypatch 设置环境变量；HIS 走 SQLite stub；
audit 写到 tmp_path/audit；不连任何真实 HIS / 真实模型服务。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import reset_event_bus


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    """配置环境变量 → 启动 lifespan → 返回 TestClient。"""
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub-model.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test-no-real-call")
    monkeypatch.setenv("MODEL_NAME", "stub-model")
    monkeypatch.setenv("HIS_DB_URL", f"sqlite:///{tmp_path}/his_stub.db")
    monkeypatch.setenv("HIS_DB_USER", "stub")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub")
    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))
    monkeypatch.setenv("AUDIT_LOG_DIR", str(tmp_path / "audit"))
    # 清空 EventBus 单例，避免上一次测试残留订阅。
    reset_event_bus()
    app = create_app()
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# 共享样例 PDF（脱敏占位 — 无任何患者可识别字段）
# ---------------------------------------------------------------------------


# 用 reportlab 现场生成最小合法 PDF（单页、含 1 个「<EXAMPLE_CLAUSE>」占位符）。
def _build_minimal_pdf_bytes() -> bytes:
    """构造一份最小合法 PDF，内含脱敏占位文本，便于模板层走通。"""
    from reportlab.pdfgen import canvas

    pdf_path = Path(os.environ.get("TMP")) / "minimal.pdf"  # type: ignore[arg-type]
    if not pdf_path.parent.exists():  # pragma: no cover - TMP 必然存在
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(pdf_path))
    c.drawString(80, 700, "<EXAMPLE_CLAUSE> settlement field sample 1")
    c.drawString(80, 680, "<EXAMPLE_CLAUSE> settlement field sample 2")
    c.drawString(80, 660, "<EXAMPLE_CLAUSE> settlement field sample 3")
    c.showPage()
    c.save()
    return pdf_path.read_bytes()


SAMPLE_TEMPLATE_ID = "violation_negative"
BAD_TEMPLATE_ID = "not_a_real_template"


# ---------------------------------------------------------------------------
# a) 正常上传
# ---------------------------------------------------------------------------


def test_upload_sample_returns_200_and_pdf_sha256(
    client: TestClient, tmp_path: Path
) -> None:
    """200 + pdf_sha256 (64 hex) + state=awaiting_confirm + hit=False。"""
    pdf_bytes = _build_minimal_pdf_bytes()
    files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
    data = {"template_id": SAMPLE_TEMPLATE_ID, "policy_type": "settlement_field"}

    resp = client.post("/api/policies/upload", files=files, data=data)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["template_id"] == SAMPLE_TEMPLATE_ID
    assert body["state"] == "awaiting_confirm"
    assert body["hit"] is False
    pdf_sha = body["pdf_sha256"]
    assert isinstance(pdf_sha, str) and len(pdf_sha) == 64
    assert all(c in "0123456789abcdef" for c in pdf_sha)
    assert isinstance(body["clause_count"], int) and body["clause_count"] >= 1
    assert isinstance(body["mapping_count"], int) and body["mapping_count"] >= 0
    # hit=False 时 tri_link 应是 list（可能为空，取决于模板兜底）
    assert isinstance(body["tri_link"], list)


# ---------------------------------------------------------------------------
# b) 超过 50 MB → 413
# ---------------------------------------------------------------------------


def test_upload_over_50mb_returns_413(client: TestClient) -> None:
    """超 50MB 字节 → 413 PDF_TOO_LARGE。"""
    # 60MB 假 PDF 字节（仅做大小校验触发；不进版面拆解）
    huge = b"%PDF-1.4\n" + b"X" * (60 * 1024 * 1024) + b"\n%%EOF\n"
    files = {"file": ("<HUGE_EXAMPLE>.pdf", huge, "application/pdf")}
    data = {"template_id": SAMPLE_TEMPLATE_ID}

    resp = client.post("/api/policies/upload", files=files, data=data)

    assert resp.status_code == 413, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "PDF_TOO_LARGE"
    assert detail["context"]["size_bytes"] == len(huge)


# ---------------------------------------------------------------------------
# c) 同 PDF 重传 → hit=True + pdf_sha256 一致
# ---------------------------------------------------------------------------


def test_reupload_same_pdf_is_idempotent_returns_same_sha256(
    client: TestClient,
) -> None:
    """同 (PDF, template_id) 第二次上传 → hit=True, pdf_sha256 与第一次一致。"""
    pdf_bytes = _build_minimal_pdf_bytes()
    files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
    data = {"template_id": SAMPLE_TEMPLATE_ID}

    r1 = client.post("/api/policies/upload", files=files, data=data)
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["hit"] is False

    r2 = client.post("/api/policies/upload", files=files, data=data)
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert body2["hit"] is True
    assert body2["pdf_sha256"] == body1["pdf_sha256"]
    # 命中时 tri_link 不返回（避免误传过期数据）
    assert body2["tri_link"] == []


# ---------------------------------------------------------------------------
# d) 未知 template_id → 400 UNKNOWN_TEMPLATE
# ---------------------------------------------------------------------------


def test_unknown_template_id_returns_400(client: TestClient) -> None:
    """template_id 不在白名单 → 400 UNKNOWN_TEMPLATE。"""
    pdf_bytes = _build_minimal_pdf_bytes()
    files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
    data = {"template_id": BAD_TEMPLATE_ID}

    resp = client.post("/api/policies/upload", files=files, data=data)

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_TEMPLATE"
    assert BAD_TEMPLATE_ID in detail["context"]["got"]
    assert "settlement_field" in detail["context"]["supported"]


# ---------------------------------------------------------------------------
# e) 非 PDF 字节 → 400
# ---------------------------------------------------------------------------


def test_non_pdf_returns_400(client: TestClient) -> None:
    """首字节非 ``%PDF`` → 400 NOT_A_PDF。"""
    files = {"file": ("<EXAMPLE_TEST>.txt", b"this is not a pdf\n", "text/plain")}
    data = {"template_id": SAMPLE_TEMPLATE_ID}

    resp = client.post("/api/policies/upload", files=files, data=data)

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "NOT_A_PDF"
