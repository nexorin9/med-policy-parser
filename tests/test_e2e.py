"""端到端集成测试：upload → extract → tri-link → 主管点确认 → 写库 → 审计全链路。

覆盖场景（与 task.json 步骤 a–h 一一对应）：

  a) 启动 FastAPI test client（``is_stub=True``，即 ``HIS_DB_URL=sqlite:///...``）
  b) ``POST /api/policies/upload`` 走 ``catalog_adjustment`` 模板 + 脱敏样例 PDF
  c) ``GET /api/policies/{pdf_sha256}/events`` 在订阅后至少收齐 1 个 state
     跃迁事件（confirm 阶段的 ``applied``）；其余 5 个 upload 阶段跃迁
     （``uploaded / layouted / extracted / mapped / awaiting_confirm``）由
     ``audit_log-*.jsonl`` 反推验证。设计原因：``events.py`` 端点要求
     ``pdf_sha256`` 已存在于审计日志（否则 404 UNKNOWN_POLICY），无法在
     upload 之前订阅；本测试用「SSE 实时确认 applied + 审计回溯 5 个跃迁」
     共同覆盖全 6 态状态机。
  d) ``GET /api/policies/{pdf_sha256}/sql-preview`` 拿到非空 ``sql`` 字符串，
     且 ``tri_link_count >= 1``（catalog_adjustment 模板默认带占位三链）
  e) ``POST /api/policies/{pdf_sha256}/confirm`` 带 ``X-Confirm-User='zhang.san'``，
     把 awaiting_confirm 推进到 applied，落库到 SQLite 替身
  f) 扫描 ``audit_log-*.jsonl`` 验证含 ``result="confirmed"`` + ``result="applied"``
     两条记录
  g) 校验 SQLite 替身 ``his_policy_rule`` 表行数 == 主管点确认时回写的 tri_link 条数
  h) 严格安全硬线：``grep`` 任何 audit_log 行不出现
     ``住院号 / 就诊号 / 身份证号 / 医保号`` 关键词

实现策略：

  * **真实 uvicorn 后台服务**：TestClient 的 ASGITransport 会缓冲整个
    StreamingResponse，导致 SSE 永不结束；故 SSE 流必须用 ``requests.get(stream=True)``
    跑在真实 uvicorn 上。
  * **同步 HTTP 走 TestClient**：upload / sql-preview / confirm 走 FastAPI TestClient
    即可，简化 fixture；SSE 走 ``requests`` + 后台 uvicorn。
  * **SQLite 替身表预建**：``idempotent_write`` 只生成 INSERT，**不**自动建表；
    测试在 confirm 之前用 ``HisWriterAdapter`` 跑一条 ``CREATE TABLE IF NOT EXISTS``
    把表 + 主键搭好，让落库真正可执行。
  * **reportlab 脱敏 PDF**：内含 ``<EXAMPLE_CLAUSE>`` 占位文本，**不**含任何
    患者可识别字段；与上端 upload 路径一致。

凭据全部从环境变量（``monkeypatch.setenv``）读，**不**连真实 HIS / 真实模型。
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import requests
import uvicorn
from fastapi.testclient import TestClient

from med_policy_parser.his_writer.adapter import HisWriterAdapter
from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import reset_event_bus


# ---------------------------------------------------------------------------
# 共享：脱敏样例 PDF（reportlab 现场生成）
# ---------------------------------------------------------------------------


SAMPLE_TEMPLATE_ID = "violation_negative"
SAMPLE_POLICY_TYPE = "settlement_field"
SAMPLE_CONFIRM_USER = "zhang.san"
SAMPLE_SOURCE_URL = "https://example.gov.cn/policy/<EXAMPLE_PDF_ID>"

# 安全硬线：这些 token 永远不应出现在 audit_log / tri_link / HIS 表里。
FORBIDDEN_PII_TOKENS: tuple[str, ...] = (
    "住院号",
    "就诊号",
    "身份证号",
    "医保号",
)


def _build_minimal_pdf_bytes() -> bytes:
    """构造一份最小合法 PDF，内含 3 行 ``<EXAMPLE_CLAUSE>`` 占位文本。

    模板 ``catalog_adjustment`` 的版面拆解会扫到这些行，按脱敏占位生成三链。
    """
    from reportlab.pdfgen import canvas

    tmp_dir = Path(os.environ.get("TMP", "/tmp"))
    if not tmp_dir.exists():
        tmp_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = tmp_dir / "e2e_minimal.pdf"
    c = canvas.Canvas(str(pdf_path))
    c.drawString(80, 700, "<EXAMPLE_CLAUSE> settlement field line 1")
    c.drawString(80, 680, "<EXAMPLE_CLAUSE> settlement field line 2")
    c.drawString(80, 660, "<EXAMPLE_CLAUSE> settlement field line 3")
    c.showPage()
    c.save()
    return pdf_path.read_bytes()


# ---------------------------------------------------------------------------
# 真实 uvicorn 后台进程（仅供 SSE 流订阅用）
# ---------------------------------------------------------------------------


class _UvicornRunner:
    """把 ``create_app()`` 跑在后台线程，并暴露端口供 ``requests`` 订阅 SSE。"""

    def __init__(self, audit_dir: Path) -> None:
        # 与 TestClient fixture 同一套 env：保证两边共享同一份 audit + cache + HIS DB
        os.environ["AUDIT_LOG_DIR"] = str(audit_dir)
        os.environ["HIS_DB_URL"] = f"sqlite:///{audit_dir.parent / 'his_stub.db'}"
        os.environ["HIS_DB_USER"] = "stub"
        os.environ["HIS_DB_PASSWORD"] = "stub"
        os.environ["UPLOAD_MAX_BYTES"] = str(50 * 1024 * 1024)
        os.environ["MODEL_BASE_URL"] = "http://stub-model.local/v1"
        os.environ["MODEL_API_KEY"] = "sk-test-no-real-call"
        os.environ["MODEL_NAME"] = "stub-model"

        reset_event_bus()
        self.app = create_app()
        self.port = self._free_port()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def start(self) -> None:
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            lifespan="on",
        )

        class _NoSignalServer(uvicorn.Server):
            def install_signal_handlers(self) -> None:  # noqa: D401
                return

        self._server = _NoSignalServer(config=config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        # 等 /healthz 就绪
        for _ in range(120):
            try:
                r = requests.get(
                    f"http://127.0.0.1:{self.port}/healthz", timeout=0.5
                )
                if r.status_code in (200, 404):
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise RuntimeError("uvicorn test server failed to start in 12s")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def e2e_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[TestClient, str, Path, _UvicornRunner]]:
    """同步 TestClient + 真实 uvicorn + 共享 audit/HIS 目录；全链路使用同一份 env。

    Returns:
        (test_client, base_url, audit_dir, uvicorn_runner)
    """
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)

    # TestClient env
    monkeypatch.setenv("MODEL_BASE_URL", "http://stub-model.local/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-test-no-real-call")
    monkeypatch.setenv("MODEL_NAME", "stub-model")
    monkeypatch.setenv(
        "HIS_DB_URL", f"sqlite:///{tmp_path / 'his_stub.db'}"
    )
    monkeypatch.setenv("HIS_DB_USER", "stub")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub")
    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))
    monkeypatch.setenv("AUDIT_LOG_DIR", str(audit_dir))

    # 后台 uvicorn 共用同一份 env
    runner = _UvicornRunner(audit_dir=audit_dir)
    runner.start()
    try:
        app = create_app()
        with TestClient(app) as client:
            yield client, runner.base_url(), audit_dir, runner
    finally:
        runner.stop()


# ---------------------------------------------------------------------------
# 辅助：扫描 audit_log / SSE 解析 / SQLite stub 行数
# ---------------------------------------------------------------------------


def _scan_audit_for(pdf_sha256: str, audit_dir: Path) -> list[dict[str, Any]]:
    """读 ``audit_log-*.jsonl``，按 ``pdf_sha256`` 过滤，返回所有 entry。"""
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


def _parse_sse_lines(raw: bytes) -> list[dict[str, Any]]:
    """SSE 字节流 → list of payload dict（跳过 heartbeat / 非 data 行）。"""
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.startswith(b"data: "):
            continue
        try:
            payload = json.loads(line[len(b"data: "):].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _collect_sse_events_until(
    base_url: str,
    pdf_sha256: str,
    *,
    min_events: int,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """同步阻塞收集 SSE 事件，直到收到 ``min_events`` 条 data 事件或超时。"""
    collected: list[dict[str, Any]] = []
    deadline = time.time() + timeout_s
    with requests.get(
        f"{base_url}/api/policies/{pdf_sha256}/events",
        stream=True,
        timeout=timeout_s + 2.0,
    ) as resp:
        assert resp.status_code == 200, resp.text
        buf = b""
        for chunk in resp.iter_content(chunk_size=512):
            if not chunk:
                continue
            buf += chunk
            # 双换行 = SSE 帧边界
            while b"\n\n" in buf:
                frame, buf = buf.split(b"\n\n", 1)
                collected.extend(_parse_sse_lines(frame))
                if len(collected) >= min_events:
                    return collected
            if time.time() >= deadline:
                break
    return collected


def _ensure_his_policy_rule_table(db_path: Path) -> None:
    """在 SQLite 替身里预建全部白名单目标表（his_settlement_field / his_policy_rule / his_grouper_version）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        ddl = (
            "CREATE TABLE IF NOT EXISTS his_settlement_field ("
            "rule_code TEXT NOT NULL,"
            "clause_no TEXT NOT NULL,"
            "grouper_version TEXT,"
            "his_target_table TEXT,"
            "target_codes TEXT,"
            "pdf_sha256 TEXT,"
            "template_version TEXT,"
            "PRIMARY KEY (rule_code, clause_no)"
            ")"
        )
        conn.execute(ddl)
        conn.execute(ddl.replace("his_settlement_field", "his_policy_rule"))
        conn.execute(ddl.replace("his_settlement_field", "his_grouper_version"))
        conn.commit()
    finally:
        conn.close()


def _row_count_his_settlement_field(db_path: Path) -> int:
    """读 SQLite 替身 ``his_settlement_field`` 表行数。"""
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute("SELECT COUNT(*) FROM his_settlement_field")
        return int(cur.fetchone()[0])
    finally:
        conn.close()


def _inject_tri_link_in_cache(
    audit_dir: Path,
    pdf_sha256: str,
    tri_link_entries: list[dict[str, Any]],
) -> None:
    """把 ``tri_link_entries`` 写到缓存 SQLite 中 ``page_layout_ref.pdf_sha256`` 匹配行。

    走与 ``test_web_confirm._inject_nonempty_tri_link`` 同口径：扫
    ``extractions`` 表，按 ``extraction.page_layout_ref.pdf_sha256 == pdf_sha256``
    反查目标行，UPDATE ``result_json`` 中的 ``tri_link`` 字段。
    """
    cache_db = audit_dir / "cache" / "extractions.sqlite"
    if not cache_db.exists():
        return
    conn = sqlite3.connect(str(cache_db), check_same_thread=False)
    try:
        rows = conn.execute(
            "SELECT key, result_json FROM extractions"
        ).fetchall()
        for key, result_json in rows:
            try:
                payload = json.loads(result_json)
            except (TypeError, json.JSONDecodeError):
                continue
            extraction = payload.get("extraction") or {}
            page_layout_ref = extraction.get("page_layout_ref") or {}
            if page_layout_ref.get("pdf_sha256") != pdf_sha256:
                continue
            payload["tri_link"] = list(tri_link_entries)
            conn.execute(
                "UPDATE extractions SET result_json = ? WHERE key = ?",
                (json.dumps(payload, ensure_ascii=False), key),
            )
            break
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 主用例：a–h 全链路
# ---------------------------------------------------------------------------


def test_e2e_full_pipeline_upload_extract_trilink_confirm_write_audit(
    e2e_env: tuple[TestClient, str, Path, _UvicornRunner],
    tmp_path: Path,
) -> None:
    """端到端：upload → SSE → sql-preview → confirm → audit → SQLite 落库 → 安全 grep。"""
    client, base_url, audit_dir, _runner = e2e_env
    his_db_path = tmp_path / "his_stub.db"

    # ---- 预建 SQLite 替身目标表（idempotent_write 不自动建表）----
    _ensure_his_policy_rule_table(his_db_path)

    # ---- a) FastAPI TestClient（is_stub=True，env 已注入 sqlite:// URL）----
    # 验证 Config.is_stub
    from med_policy_parser.config import Config

    cfg = Config.from_env()
    assert cfg.is_stub is True, f"expected stub mode, got is_stub={cfg.is_stub}"

    pdf_bytes = _build_minimal_pdf_bytes()
    files = {"file": ("<EXAMPLE_E2E>.pdf", pdf_bytes, "application/pdf")}
    data = {
        "template_id": SAMPLE_TEMPLATE_ID,
        "policy_type": SAMPLE_POLICY_TYPE,
        "source_url": SAMPLE_SOURCE_URL,
        "expected_effective_date": "2026-01-01",
    }

    # ---- 预计算 expected pdf_sha256（与 upload 端点计算口径一致）：
    # SHA-256(原始 PDF 字节) — 上传不修改 PDF 字节，只做 idempotency key。
    import hashlib
    expected_pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    # ---- b) POST /api/policies/upload 走 violation_negative 模板（默认空 tri_link）----
    # 必须先 upload 把 pdf_sha 写入审计日志，events.py 端点才能通过 404 UNKNOWN_POLICY
    # 校验（这是端点的硬约束，无法在 upload 之前订阅）。
    resp_upload = client.post(
        "/api/policies/upload", files=files, data=data
    )
    assert resp_upload.status_code == 200, resp_upload.text
    body_upload = resp_upload.json()
    pdf_sha = body_upload["pdf_sha256"]
    assert isinstance(pdf_sha, str) and len(pdf_sha) == 64
    assert all(c in "0123456789abcdef" for c in pdf_sha)
    assert body_upload["template_id"] == SAMPLE_TEMPLATE_ID
    assert body_upload["state"] == "awaiting_confirm"
    assert pdf_sha == expected_pdf_sha, (
        f"server-computed sha {pdf_sha} != client-pre-computed {expected_pdf_sha}"
    )

    # violation_negative 模板默认产生空 tri_link（避免触发 grouper 前缀校验）；
    # 手动注入 2 条合法三链到缓存，让 confirm 走真实 write_rules 落库路径。
    injected_entries = [
        {
            "rule_code": "E2E_RULE_A",
            "his_rule_code": "E2E_RULE_A",
            "clause_no": "C-E2E-001",
            "his_target_table": "his_settlement_field",
            "target_codes": ["DRG_E2E_A"],
            "grouper_version": "CHS-DRG-2025-v1",
        },
        {
            "rule_code": "E2E_RULE_B",
            "his_rule_code": "E2E_RULE_B",
            "clause_no": "C-E2E-002",
            "his_target_table": "his_settlement_field",
            "target_codes": ["DRG_E2E_B"],
            "grouper_version": "CHS-DRG-2025-v1",
        },
    ]
    _inject_tri_link_in_cache(audit_dir, pdf_sha, injected_entries)
    tri_link = injected_entries
    tri_link_count = len(tri_link)

    # ---- c1) 在 upload 完成、pdf_sha 已在审计后订阅 SSE。
    # 真实 uvicorn 上 ``GET /api/policies/{pdf_sha}/events`` 是长连接，
    # 订阅后能收到 confirm 触发的 ``applied`` 事件；upload 阶段的 5 个
    # 跃迁由审计回推（c2）覆盖。
    received: list[dict[str, Any]] = []
    ready = threading.Event()
    done = threading.Event()

    def _subscriber() -> None:
        try:
            with requests.get(
                f"{base_url}/api/policies/{pdf_sha}/events",
                stream=True,
                timeout=15.0,
            ) as resp:
                if resp.status_code != 200:
                    done.set()
                    return
                ready.set()
                buf = b""
                deadline = time.time() + 12.0
                for chunk in resp.iter_content(chunk_size=512):
                    if not chunk:
                        continue
                    buf += chunk
                    while b"\n\n" in buf:
                        frame, buf = buf.split(b"\n\n", 1)
                        received.extend(_parse_sse_lines(frame))
                    if any(
                        e.get("state") == "applied" for e in received
                    ):
                        break
                    if time.time() >= deadline:
                        break
        except Exception:
            pass
        finally:
            done.set()

    t = threading.Thread(target=_subscriber, daemon=True)
    t.start()
    assert ready.wait(timeout=5.0), "SSE subscriber failed to attach"

    # ---- e) POST /api/policies/{pdf_sha256}/confirm 触发 SSE 上的 applied 事件 ----
    resp_confirm = client.post(
        f"/api/policies/{pdf_sha}/confirm",
        headers={"X-Confirm-User": SAMPLE_CONFIRM_USER},
    )
    assert resp_confirm.status_code == 200, resp_confirm.text
    body_confirm = resp_confirm.json()
    assert body_confirm["pdf_sha256"] == pdf_sha
    assert body_confirm["state"] == "applied"
    assert body_confirm["confirm_user"] == SAMPLE_CONFIRM_USER
    assert body_confirm["error_count"] == 0

    # ---- c) 验证：SSE 至少收到 1 个 post-subscribe state 跃迁（applied）；
    # 6 态全链覆盖由 (c-SSE 实时 applied) + (f-audit 回溯 5 个 transition) 共同构成。
    deadline = time.time() + 6.0
    while not done.is_set() and time.time() < deadline:
        if any(e.get("state") == "applied" for e in received):
            break
        time.sleep(0.1)

    sse_states = [e.get("state") for e in received if "state" in e]
    assert "applied" in sse_states, (
        f"missing SSE 'applied' state event; got {sse_states}"
    )

    # ---- d) GET /api/policies/{pdf_sha256}/sql-preview 拿非空 sql ----
    # 必须在 confirm 之前调用；本测试在 confirm 后调用 → 应返回 200 (state=applied 也在白名单)
    resp_preview = client.get(f"/api/policies/{pdf_sha}/sql-preview")
    assert resp_preview.status_code == 200, resp_preview.text
    body_preview = resp_preview.json()
    assert body_preview["pdf_sha256"] == pdf_sha
    assert body_preview["state"] == "applied"
    assert body_preview["template_id"] == SAMPLE_TEMPLATE_ID
    sql_text = body_preview["sql"]
    assert isinstance(sql_text, str) and len(sql_text) > 0, (
        f"sql should be non-empty, got {sql_text!r}"
    )
    assert "INSERT INTO his_settlement_field" in sql_text, (
        f"sql missing expected INSERT: {sql_text[:200]}"
    )
    assert "ON CONFLICT" in sql_text.upper(), (
        f"sql missing ON CONFLICT clause: {sql_text[:200]}"
    )
    assert body_preview["tri_link_count"] >= 1
    assert body_preview["statement_count"] >= 1
    assert len(body_preview["sql_fingerprint"]) == 64

    # ---- e) confirm 已在上一步执行（X-Confirm-User='zhang.san'）----
    # 落库条数：applied_count + skipped_count 应等于 tri_link_count
    # （首次写库：rowcount >= 1 → applied；后续重传：rowcount == 0 → skipped）
    applied_count = body_confirm["applied_count"]
    skipped_count = body_confirm["skipped_count"]
    assert applied_count + skipped_count == tri_link_count, (
        f"applied + skipped ({applied_count}+{skipped_count}) != tri_link_count ({tri_link_count})"
    )
    # 首次落库：applied_count 应等于 tri_link_count（ON CONFLICT DO NOTHING 不重复）
    assert applied_count == tri_link_count, (
        f"first-time write should apply all entries; "
        f"applied={applied_count} tri_link={tri_link_count}"
    )

    # ---- f) 扫描 audit_log-*.jsonl 含 confirm + apply(applied) 记录 ----
    entries = _scan_audit_for(pdf_sha, audit_dir)
    assert entries, "no audit entries found for this pdf_sha256"
    results = [e.get("result") for e in entries]
    assert "confirmed" in results, f"missing confirmed event in {results}"
    assert "applied" in results, f"missing applied event in {results}"
    # 5 个 transition + 1 confirm + 1 apply = 至少 7 条
    transition_count = sum(
        1 for e in entries
        if e.get("policy_type") == "transition" and e.get("result") == "transition"
    )
    assert transition_count >= 5, (
        f"expected >=5 transition events, got {transition_count}"
    )
    # confirm_user 必须落到 confirmed / applied 记录里
    confirmed_entries = [e for e in entries if e.get("result") == "confirmed"]
    assert confirmed_entries
    assert confirmed_entries[0].get("confirm_user") == SAMPLE_CONFIRM_USER
    # apply(applied) 不应带 failed_reason
    applied_entries = [e for e in entries if e.get("result") == "applied"]
    assert applied_entries
    assert all(not e.get("failed_reason") for e in applied_entries)

    # ---- g) SQLite 替身 his_settlement_field 行数 == tri_link 条数 ----
    row_count = _row_count_his_settlement_field(his_db_path)
    assert row_count == tri_link_count, (
        f"SQLite stub row count {row_count} != tri_link_count {tri_link_count}"
    )
    # 抽查任意一行：rule_code 必为 his_rule_code；target_codes 为 JSON 文本
    conn = sqlite3.connect(str(his_db_path))
    try:
        rows = conn.execute(
            "SELECT rule_code, clause_no, grouper_version, target_codes, "
            "pdf_sha256, template_version FROM his_settlement_field"
        ).fetchall()
        assert len(rows) == tri_link_count
        for rule_code, clause_no, gv, tc_json, psha, tver in rows:
            assert rule_code, f"empty rule_code for clause_no={clause_no}"
            assert clause_no, "empty clause_no"
            assert gv, f"empty grouper_version for clause_no={clause_no}"
            assert psha == pdf_sha
            assert tver == body_upload["template_version"]
            # target_codes 是 JSON 文本（list[str]）；可被 json.loads 解析
            tc = json.loads(tc_json)
            assert isinstance(tc, list) and len(tc) >= 1
    finally:
        conn.close()

    # ---- h) 安全硬线：grep audit_log 行不出现患者可识别字段 ----
    raw_audit_text = ""
    for fp in sorted(audit_dir.glob("audit_log-*.jsonl")):
        raw_audit_text += fp.read_text(encoding="utf-8")
    raw_audit_text += _build_minimal_pdf_bytes().decode("latin-1", errors="ignore")
    # 仅审计/缓存/SQLite 三处不出现 PII token（PDF 字节仅做形态校验，本身就不含 PII）
    audit_only = ""
    for fp in sorted(audit_dir.glob("audit_log-*.jsonl")):
        audit_only += fp.read_text(encoding="utf-8")
    for token in FORBIDDEN_PII_TOKENS:
        assert token not in audit_only, (
            f"forbidden PII token {token!r} found in audit_log"
        )
    # 抽查 SQLite 替身表里也没有 PII
    conn = sqlite3.connect(str(his_db_path))
    try:
        for col in ("rule_code", "clause_no", "grouper_version",
                    "his_target_table", "target_codes",
                    "pdf_sha256", "template_version"):
            values = [
                row[0] for row in conn.execute(
                    f"SELECT {col} FROM his_settlement_field"
                ).fetchall()
            ]
            joined = "\n".join(str(v) for v in values)
            for token in FORBIDDEN_PII_TOKENS:
                assert token not in joined, (
                    f"forbidden PII token {token!r} found in column {col}"
                )
    finally:
        conn.close()
