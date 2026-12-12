"""``GET /api/policies/{pdf_sha256}/sql-preview`` SQL 草稿预览端点测试。

覆盖 4 个场景：

  a) mapped 状态返回 200 + sql 字段（字段值已脱敏占位）
  b) uploaded / layouted 状态返回 409
  c) 失效 pdf_sha256 返回 404（malformed & not-in-audit 两种）
  d) sql 字符串可被 sqlglot.parse() 解析（statement_count >= 1）

实现策略：

  * 走 FastAPI TestClient + monkeypatch env（与 test_web_upload / test_web_confirm 一致）；
    HIS 走 SQLite stub；audit 写到 ``tmp_path/audit``。
  * 「mapped 状态」用「直接写 audit JSONL + 直接写 cache SQLite」构造（不依赖真实
    流水线时序），与 ``_lookup_state`` 反推口径严格对齐。
  * ``tri_link`` 注入 1 条占位 entry（含 ``his_target_table ∈ LEGAL_HIS_TARGET_TABLES``
    的 ``his_policy_rule``），让 ``render_sql_preview`` 真正产生 INSERT 语句，
    方便验证 (d)。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pytest
import sqlglot
from fastapi.testclient import TestClient

from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import reset_event_bus


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    """与 test_web_upload / test_web_confirm 同一套 fixture。"""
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
# 共享工具
# ---------------------------------------------------------------------------


def _build_minimal_pdf_bytes() -> bytes:
    """构造一份最小合法 PDF（与 test_web_confirm 一致）。"""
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


def _append_audit_transition(
    audit_dir: Path,
    pdf_sha256: str,
    from_state: str,
    to_state: str,
) -> None:
    """往 ``audit_log-2026-10.jsonl`` 追加一条 transition 事件。"""
    audit_dir.mkdir(parents=True, exist_ok=True)
    log_path = audit_dir / "audit_log-2026-10.jsonl"
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entry = {
        "ts": ts,
        "policy_type": "transition",
        "result": "transition",
        "policy_id": pdf_sha256[:16],
        "pdf_sha256": pdf_sha256,
        "template_id": SAMPLE_TEMPLATE_ID,
        "template_version": "2025-v1",
        "from_state": from_state,
        "to_state": to_state,
        "actor": "system",
        "note": "",
    }
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _inject_cache_row(
    audit_dir: Path,
    pdf_sha256: str,
    tri_link: list[dict[str, Any]],
) -> None:
    """直接写 ``cache/extractions.sqlite`` 一条占位 row，匹配该 pdf_sha256。

    缓存表结构（与 ``pipeline.idempotency._SCHEMA`` 一致）：

        extractions(key TEXT PK, result_json TEXT, created_at TEXT, hit_count INT)

    行为：
      * 若库内已存在 ``page_layout_ref.pdf_sha256 == pdf_sha256`` 的 row（典型情形：
        ``_upload`` 走完真实流水线后留下的占位 tri_link 为空行），则**就地
        UPDATE** result_json，保持原 key 不变，避免 ``_load_tri_link_and_template``
        按入库顺序取到旧 row；
      * 否则 INSERT 一条以 ``test-<pdf_sha8>`` 为 key 的新 row。

    result_json 形态（与 ``build_tri_link`` 出口一致）：

        {
            "extraction": {
                "template_id":     "...",
                "template_version":"...",
                "page_layout_ref": {"pdf_sha256": "..."},
                "clauses":         [...],
            },
            "tri_link":         [...],
        }
    """
    cache_dir = audit_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_db = cache_dir / "extractions.sqlite"

    conn = sqlite3.connect(str(cache_db), check_same_thread=False)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS extractions (
                key         TEXT PRIMARY KEY,
                result_json TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                hit_count   INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = {
            "extraction": {
                "template_id": SAMPLE_TEMPLATE_ID,
                "template_version": "2025-v1",
                "page_layout_ref": {"pdf_sha256": pdf_sha256},
                "clauses": [],
            },
            "tri_link": tri_link,
        }
        new_json = json.dumps(payload, ensure_ascii=False)

        # 1) 先查 row 是否已存在（按 page_layout_ref.pdf_sha256 匹配）
        existing = conn.execute(
            "SELECT key FROM extractions"
        ).fetchall()
        matched_key: str | None = None
        for (k,) in existing:
            try:
                row = conn.execute(
                    "SELECT result_json FROM extractions WHERE key = ?", (k,)
                ).fetchone()
                if row is None:
                    continue
                obj = json.loads(row[0])
                ref = (obj.get("extraction") or {}).get("page_layout_ref") or {}
                if ref.get("pdf_sha256") == pdf_sha256:
                    matched_key = k
                    break
            except (TypeError, json.JSONDecodeError):
                continue

        if matched_key is not None:
            conn.execute(
                "UPDATE extractions SET result_json = ? WHERE key = ?",
                (new_json, matched_key),
            )
        else:
            key = f"test-{pdf_sha256[:8]}"
            conn.execute(
                "INSERT OR REPLACE INTO extractions (key, result_json, created_at, hit_count) "
                "VALUES (?, ?, ?, ?)",
                (key, new_json, ts, 0),
            )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# a) mapped 状态返回 200 + sql 字段
# ---------------------------------------------------------------------------


def test_sql_preview_mapped_state_returns_200_with_sql(
    client: TestClient, tmp_path: Path
) -> None:
    """状态=mapped（transitions=3）→ 200 + sql 字段 + 字段值已脱敏占位。"""
    pdf_sha = "a" * 64
    audit_dir = tmp_path / "audit"

    # 写 3 条 transition：<none>→uploaded, uploaded→layouted, layouted→extracted
    # （计数到 3 → _lookup_state 返回 "mapped"）。
    for from_s, to_s in (
        ("<none>", "uploaded"),
        ("uploaded", "layouted"),
        ("layouted", "extracted"),
    ):
        _append_audit_transition(audit_dir, pdf_sha, from_s, to_s)

    # 注入 1 条占位 tri_link（含合法 his_target_table）
    _inject_cache_row(
        audit_dir,
        pdf_sha,
        [
            {
                "his_rule_code": "HIS_RULE_MAPPED01",
                "clause_no": "C-MAP",
                "his_target_table": "his_policy_rule",
                "target_codes": ["DRG_M"],
                "grouper_version": "CHS-DRG-2025-v1",
            }
        ],
    )

    resp = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pdf_sha256"] == pdf_sha
    assert body["state"] == "mapped"
    assert body["template_id"] == SAMPLE_TEMPLATE_ID
    assert isinstance(body["sql"], str) and body["sql"]
    assert body["tri_link_count"] == 1
    # 字段值已脱敏占位：不应出现真实 DRG 编码、真实 clause_no 或真实 pdf_sha
    assert "<EXAMPLE_DRG>" in body["sql"]
    assert "<sha256>" in body["sql"]
    assert "DRG_M" not in body["sql"]
    assert "C-MAP" in body["sql"]  # clause_no 例外保留（审计链唯一锚点）
    assert pdf_sha not in body["sql"]
    # 顶部 banner 必须是「预览」说明
    assert "待落库 SQL 草稿" in body["sql"]
    # sqlglot 解析应能产生至少 1 条非空 INSERT 语句
    assert body["statement_count"] >= 1
    # 指纹是 64 字符小写 hex
    assert isinstance(body["sql_fingerprint"], str)
    assert len(body["sql_fingerprint"]) == 64
    int(body["sql_fingerprint"], 16)  # 可被解析为 16 进制


# ---------------------------------------------------------------------------
# b) 非 allowed 状态（uploaded / layouted）→ 409
# ---------------------------------------------------------------------------


def test_sql_preview_layouted_state_returns_409(
    client: TestClient, tmp_path: Path
) -> None:
    """状态=layouted（transitions=1）→ 409 INVALID_TRANSITION。"""
    pdf_sha = "b" * 64
    audit_dir = tmp_path / "audit"
    _append_audit_transition(audit_dir, pdf_sha, "uploaded", "layouted")

    resp = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_TRANSITION"
    assert detail["context"]["current_state"] == "layouted"
    assert detail["context"]["pdf_sha256"] == pdf_sha
    # 响应里 allowed_states 显式列出（便于前端/主管确认）
    assert set(detail["context"]["allowed_states"]) == {
        "mapped",
        "awaiting_confirm",
        "applied",
    }


def test_sql_preview_extracted_state_returns_409(
    client: TestClient, tmp_path: Path
) -> None:
    """状态=extracted（transitions=2）→ 409 INVALID_TRANSITION。"""
    pdf_sha = "c" * 64
    audit_dir = tmp_path / "audit"
    for from_s, to_s in (
        ("<none>", "uploaded"),
        ("uploaded", "layouted"),
    ):
        _append_audit_transition(audit_dir, pdf_sha, from_s, to_s)

    resp = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "INVALID_TRANSITION"
    assert detail["context"]["current_state"] == "extracted"


# ---------------------------------------------------------------------------
# c) 失效 pdf_sha256 → 404
# ---------------------------------------------------------------------------


def test_sql_preview_malformed_pdf_sha256_returns_404(
    client: TestClient,
) -> None:
    """格式非 64hex → 404 UNKNOWN_POLICY。"""
    resp = client.get("/api/policies/not-a-sha256/sql-preview")
    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_POLICY"


def test_sql_preview_unknown_pdf_sha256_returns_404(
    client: TestClient,
) -> None:
    """64hex 合法但审计中查无 → 404 UNKNOWN_POLICY。"""
    pdf_sha = "d" * 64
    resp = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_POLICY"
    # pdf_sha 回传（即使无 audit 条目）
    assert detail["context"]["pdf_sha256"] == pdf_sha


# ---------------------------------------------------------------------------
# d) sql 字符串可被 sqlglot.parse() 解析
# ---------------------------------------------------------------------------


def test_sql_preview_sql_is_parseable_by_sqlglot(
    client: TestClient, tmp_path: Path
) -> None:
    """响应中的 sql 字段必须能被 sqlglot.parse() 解析出至少 1 条 INSERT 语句。"""
    pdf_sha = "e" * 64
    audit_dir = tmp_path / "audit"

    # 3 条 transition → mapped；再 1 条 → awaiting_confirm（用于覆盖 awaiting_confirm 分支）
    for from_s, to_s in (
        ("<none>", "uploaded"),
        ("uploaded", "layouted"),
        ("layouted", "extracted"),
    ):
        _append_audit_transition(audit_dir, pdf_sha, from_s, to_s)
    _append_audit_transition(audit_dir, pdf_sha, "extracted", "mapped")
    _append_audit_transition(audit_dir, pdf_sha, "mapped", "awaiting_confirm")

    _inject_cache_row(
        audit_dir,
        pdf_sha,
        [
            {
                "his_rule_code": "HIS_RULE_PARSE01",
                "clause_no": "C-PARSE",
                "his_target_table": "his_policy_rule",
                "target_codes": ["DRG_PARSE"],
                "grouper_version": "CHS-DRG-2025-v1",
            },
            {
                "his_rule_code": "HIS_RULE_PARSE02",
                "clause_no": "C-PARSE-2",
                "his_target_table": "his_grouper_version",
                "target_codes": ["DRG_PARSE_2"],
                "grouper_version": "CHS-DRG-2025-v1",
            },
        ],
    )

    resp = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "awaiting_confirm"
    assert body["tri_link_count"] == 2

    # 直接 sqlglot.parse 一次（路由内已 count_statements 校验过；这里端到端再核一次）
    parsed = sqlglot.parse(body["sql"], dialect="postgres")
    non_empty = [s for s in parsed if s is not None]
    # statement_count 字段应与 sqlglot 解析结果一致
    assert body["statement_count"] == len(non_empty)
    assert body["statement_count"] >= 1
    # 至少有一条 INSERT 关键字
    assert any("INSERT" in s.sql(dialect="postgres").upper() for s in non_empty)
    # ON CONFLICT 子句必须出现（idempotent_write 必备）
    assert any(
        "ON CONFLICT" in s.sql(dialect="postgres").upper() for s in non_empty
    )


# ---------------------------------------------------------------------------
# bonus: awaiting_confirm 状态（upload 真实流水线 → 200）
# ---------------------------------------------------------------------------


def test_sql_preview_awaiting_confirm_state_returns_200(
    client: TestClient, tmp_path: Path
) -> None:
    """状态=awaiting_confirm（真实 upload 走完，transitions>=4）→ 200 + sql。"""
    pdf_sha = _upload(client)
    # violation_negative 默认 tri_link 为空；注入 1 条占位让 render 有内容
    cache_db = tmp_path / "audit" / "cache" / "extractions.sqlite"
    assert cache_db.exists(), "upload should have created the cache db"
    _inject_cache_row(
        tmp_path / "audit",
        pdf_sha,
        [
            {
                "his_rule_code": "HIS_RULE_AWAIT01",
                "clause_no": "C-AWAIT",
                "his_target_table": "his_policy_rule",
                "target_codes": ["DRG_A"],
                "grouper_version": "CHS-DRG-2025-v1",
            }
        ],
    )

    resp = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 真实 upload 走完的最终状态可能是 awaiting_confirm 或 applied（取决于 _inject
    # 时序），两者都应在 allowed 集合内
    assert body["state"] in ("awaiting_confirm", "applied")
    assert body["tri_link_count"] == 1
    # 脱敏占位 + INSERT 必须出现
    assert "<EXAMPLE_DRG>" in body["sql"]
    assert "INSERT" in body["sql"].upper()
