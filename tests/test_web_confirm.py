"""``POST /api/policies/{pdf_sha256}/confirm`` 主管确认端点测试。

覆盖 5 个场景：

  a) confirm 缺 X-Confirm-User 头部返回 401
  b) confirm 成功推进到 applied 并写 audit
  c) HIS 写库失败回 awaiting_confirm 不静默
  d) 非 awaiting_confirm 状态确认返回 409
  e) confirm 后二次 confirm 返回 409（已 applied）

实现策略：

  * 全部走 FastAPI TestClient + monkeypatch 设置环境变量（与 test_web_upload 一致）；
    HIS 走 SQLite stub；audit 写到 tmp_path/audit。
  * 写库失败用例通过 monkeypatch ``med_policy_parser.web.routes.confirm.write_rules``
    抛 ``WriteFailedError``，避免伪造数据库连接。
  * audit 断言用「扫描 audit_log-*.jsonl + 按 pdf_sha256 过滤 + 按 result
    分桶计数」，与 ``_lookup_state`` 反推口径一致。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from med_policy_parser.errors import WriteFailedError
from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import reset_event_bus


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    """与 test_web_upload 同一套 fixture：env vars + reset_event_bus + TestClient。"""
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
# 共享样例 PDF（脱敏占位 — 无任何患者可识别字段）
# ---------------------------------------------------------------------------


def _build_minimal_pdf_bytes() -> bytes:
    """构造一份最小合法 PDF，内含脱敏占位文本。"""
    from reportlab.pdfgen import canvas

    pdf_path = Path(os.environ.get("TMP")) / "minimal.pdf"  # type: ignore[arg-type]
    if not pdf_path.parent.exists():  # pragma: no cover
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(pdf_path))
    c.drawString(80, 700, "<EXAMPLE_CLAUSE> settlement field sample 1")
    c.drawString(80, 680, "<EXAMPLE_CLAUSE> settlement field sample 2")
    c.drawString(80, 660, "<EXAMPLE_CLAUSE> settlement field sample 3")
    c.showPage()
    c.save()
    return pdf_path.read_bytes()


SAMPLE_TEMPLATE_ID = "violation_negative"


def _upload(client: TestClient) -> str:
    """走真实 upload 端点把 PDF 推到 awaiting_confirm 状态，返回 pdf_sha256。"""
    pdf_bytes = _build_minimal_pdf_bytes()
    files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
    data = {"template_id": SAMPLE_TEMPLATE_ID, "policy_type": "settlement_field"}
    r = client.post("/api/policies/upload", files=files, data=data)
    assert r.status_code == 200, r.text
    return r.json()["pdf_sha256"]


def _inject_nonempty_tri_link(
    audit_dir: Path, pdf_sha256: str
) -> None:
    """把缓存 SQLite 中该 pdf_sha256 对应行的 tri_link 改成非空。

    confirm.py 在 _load_tri_link_and_template 走 SQL ``SELECT result_json`` 全表扫描
    路径，只要 result_json 中的 ``tri_link`` 非空就走真实 write_rules 调用。
    模板默认可能产生空 tri_link（violation_negative），故测试 c 需要把
    缓存里的 tri_link 改写为 1 条占位 entry，确保 monkeypatch 后的 write_rules
    真正被调用。
    """
    import sqlite3

    cache_db = audit_dir / "cache" / "extractions.sqlite"
    if not cache_db.exists():
        # 测试 b/e 第一次会经过这条路径；T25 测试结束时不留 cache。
        return
    conn = sqlite3.connect(str(cache_db), check_same_thread=False)
    try:
        rows = conn.execute("SELECT key, result_json FROM extractions").fetchall()
        for key, result_json in rows:
            try:
                payload = json.loads(result_json)
            except (TypeError, json.JSONDecodeError):
                continue
            extraction = payload.get("extraction") or {}
            page_layout_ref = extraction.get("page_layout_ref") or {}
            if page_layout_ref.get("pdf_sha256") != pdf_sha256:
                continue
            # 注入 1 条占位 tri_link（rule_code/target_codes 仅满足 _load 即可；
            # 真实写库被 monkeypatch，不校验白名单）
            payload["tri_link"] = [
                {
                    "rule_code": "TEST_RULE",
                    "clause_no": "C-001",
                    "his_target_table": "his_rule_whitelist",
                    "target_codes": ["DRG_TEST"],
                    "grouper_version": "CHS-DRG-2025-v1",
                }
            ]
            conn.execute(
                "UPDATE extractions SET result_json = ? WHERE key = ?",
                (json.dumps(payload), key),
            )
            break
        conn.commit()
    finally:
        conn.close()


def _scan_audit_for(pdf_sha256: str, audit_dir: Path) -> list[dict[str, Any]]:
    """读 audit_log-*.jsonl，过滤该 pdf_sha256 的所有 entry。"""
    if not audit_dir.exists():
        return []
    out: list[dict[str, Any]] = []
    for fp in sorted(audit_dir.glob("audit_log-*.jsonl")):
        for line in fp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("pdf_sha256") == pdf_sha256:
                out.append(entry)
    return out


# ---------------------------------------------------------------------------
# a) confirm 缺 X-Confirm-User 头部返回 401
# ---------------------------------------------------------------------------


def test_confirm_missing_header_returns_401(
    client: TestClient, tmp_path: Path
) -> None:
    """未传 X-Confirm-User → 401 MISSING_CONFIRM_HEADER。"""
    pdf_sha = _upload(client)

    # 故意不传 X-Confirm-User
    resp = client.post(f"/api/policies/{pdf_sha}/confirm")

    assert resp.status_code == 401, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "MISSING_CONFIRM_HEADER"
    # 没有 confirm_user，应无 applied / confirmed 审计条目
    audit_entries = _scan_audit_for(pdf_sha, tmp_path / "audit")
    assert not any(e.get("result") == "confirmed" for e in audit_entries)
    assert not any(e.get("result") == "applied" for e in audit_entries)


def test_confirm_blank_header_returns_401(
    client: TestClient, tmp_path: Path
) -> None:
    """X-Confirm-User 为纯空白 → 401（不视为已确认）。"""
    pdf_sha = _upload(client)

    resp = client.post(
        f"/api/policies/{pdf_sha}/confirm", headers={"X-Confirm-User": "   "}
    )

    assert resp.status_code == 401, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "MISSING_CONFIRM_HEADER"


# ---------------------------------------------------------------------------
# b) confirm 成功推进到 applied 并写 audit
# ---------------------------------------------------------------------------


def test_confirm_success_advances_to_applied(
    client: TestClient, tmp_path: Path
) -> None:
    """upload → confirm 正常路径：200 + state=applied + audit 含 confirm/apply(applied)。"""
    pdf_sha = _upload(client)

    resp = client.post(
        f"/api/policies/{pdf_sha}/confirm",
        headers={"X-Confirm-User": "supervisor_zhang"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pdf_sha256"] == pdf_sha
    assert body["state"] == "applied"
    assert body["confirm_user"] == "supervisor_zhang"
    assert isinstance(body["applied_count"], int)
    assert isinstance(body["skipped_count"], int)
    assert isinstance(body["error_count"], int)
    assert body["error_count"] == 0
    assert isinstance(body["per_entry"], list)

    # audit 必须同时含 confirmed + applied(applied) 事件
    entries = _scan_audit_for(pdf_sha, tmp_path / "audit")
    results = [e.get("result") for e in entries]
    assert "confirmed" in results, f"missing confirmed event in {results}"
    assert "applied" in results, f"missing applied(applied) event in {results}"
    # confirm 事件应记录 confirm_user
    confirmed_entries = [e for e in entries if e.get("result") == "confirmed"]
    assert confirmed_entries[0].get("confirm_user") == "supervisor_zhang"
    # apply(applied) 不应带 failed_reason
    applied_entries = [e for e in entries if e.get("result") == "applied"]
    assert all(not e.get("failed_reason") for e in applied_entries)


# ---------------------------------------------------------------------------
# c) HIS 写库失败回 awaiting_confirm 不静默
# ---------------------------------------------------------------------------


def test_confirm_his_write_failed_rolls_back_to_awaiting_confirm(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIS 写库抛 WriteFailedError → 502 WRITE_FAILED，状态回退 + audit(rolled_back)。"""
    pdf_sha = _upload(client)

    # violation_negative 模板默认 tri_link 为空，会走 empty-tri-link 分支。
    # 注入 1 条占位 tri_link，确保 write_rules 真正被调用，monkeypatch 生效。
    _inject_nonempty_tri_link(tmp_path / "audit", pdf_sha)

    # monkeypatch write_rules 抛 WriteFailedError
    from med_policy_parser.web.routes import confirm as confirm_mod

    def _fake_write_failed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise WriteFailedError(
            "simulated HIS write failure (sqlite stub constraint)",
            context={"pdf_sha256": kwargs.get("pdf_sha256", "")},
        )

    monkeypatch.setattr(confirm_mod, "write_rules", _fake_write_failed)

    resp = client.post(
        f"/api/policies/{pdf_sha}/confirm",
        headers={"X-Confirm-User": "supervisor_li"},
    )

    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "WRITE_FAILED"
    # 不允许静默改数据：必须写出 audit 失败原因
    assert detail["context"]["pdf_sha256"] == pdf_sha

    entries = _scan_audit_for(pdf_sha, tmp_path / "audit")
    results = [e.get("result") for e in entries]
    # 必须出现 confirm + rolled_back
    assert "confirmed" in results, f"missing confirmed event in {results}"
    assert "rolled_back" in results, f"missing rolled_back event in {results}"
    # rolled_back 必须带 failed_reason
    rolled_back = [e for e in entries if e.get("result") == "rolled_back"]
    assert rolled_back, "no rolled_back entry found"
    assert rolled_back[0].get("failed_reason"), (
        f"rolled_back without failed_reason: {rolled_back[0]}"
    )
    # 不能出现 applied（状态机回退后 state 仍是 awaiting_confirm）
    assert "applied" not in results, f"unexpected applied after rollback: {results}"


# ---------------------------------------------------------------------------
# d) 非 awaiting_confirm 状态确认返回 409
# ---------------------------------------------------------------------------


def test_confirm_without_prior_upload_returns_409(
    client: TestClient, tmp_path: Path
) -> None:
    """未上传的 64hex pdf_sha256 → 409 INVALID_TRANSITION（无任何 audit 条目）。"""
    # 构造一个合法 64hex 但从未 upload 过的 sha
    fake_sha = "a" * 64

    resp = client.post(
        f"/api/policies/{fake_sha}/confirm",
        headers={"X-Confirm-User": "supervisor_wang"},
    )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_TRANSITION"
    # current_state 应当是 "<none>" 或 "uploaded"（取决于之前有没有类似操作）
    assert detail["context"]["current_state"] in ("<none>", "uploaded")

    # 不能写 audit confirm / apply
    entries = _scan_audit_for(fake_sha, tmp_path / "audit")
    assert not any(e.get("result") == "confirmed" for e in entries)
    assert not any(
        e.get("result") in ("applied", "rolled_back") for e in entries
    )


def test_confirm_malformed_sha256_returns_400(
    client: TestClient, tmp_path: Path
) -> None:
    """路径参数非 64hex → 400 INVALID_PDF_SHA256（优先级高于 401/409）。"""
    resp = client.post(
        "/api/policies/not-a-sha256/confirm",
        headers={"X-Confirm-User": "supervisor_zhang"},
    )
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_PDF_SHA256"


# ---------------------------------------------------------------------------
# e) confirm 后二次 confirm 返回 409（已 applied）
# ---------------------------------------------------------------------------


def test_confirm_double_confirm_returns_409(
    client: TestClient, tmp_path: Path
) -> None:
    """第一次 confirm → applied；第二次 confirm → 409 INVALID_TRANSITION。"""
    pdf_sha = _upload(client)

    # 第一次成功
    r1 = client.post(
        f"/api/policies/{pdf_sha}/confirm",
        headers={"X-Confirm-User": "supervisor_zhao"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["state"] == "applied"

    # 第二次同样工号也应被拒
    r2 = client.post(
        f"/api/policies/{pdf_sha}/confirm",
        headers={"X-Confirm-User": "supervisor_zhao"},
    )
    assert r2.status_code == 409, r2.text
    detail = r2.json()["detail"]
    assert detail["code"] == "INVALID_TRANSITION"
    assert detail["context"]["current_state"] == "applied"
    # pdf_sha256 回传
    assert detail["context"]["pdf_sha256"] == pdf_sha

    # audit 上不应出现第二次 confirm / apply
    entries = _scan_audit_for(pdf_sha, tmp_path / "audit")
    confirmed_count = sum(1 for e in entries if e.get("result") == "confirmed")
    applied_count = sum(1 for e in entries if e.get("result") == "applied")
    assert confirmed_count == 1, f"expected 1 confirmed, got {confirmed_count}"
    assert applied_count == 1, f"expected 1 applied, got {applied_count}"
