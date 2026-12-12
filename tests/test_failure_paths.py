"""失败路径压力测试 —— 6 个故障场景的端到端验证。

覆盖场景（与 task.json Task 31 一一对应）：

  a) ``idempotency.load_or_compute`` 同 key 调用 10 次 → ``compute_fn`` 调用计数 == 1
     （缓存命中路径，不应重复计算）
  b) ``his_writer.write_rules`` 写 ``his_patient``（白名单外）→ 抛
     ``WhitelistViolationError``（code="WHITELIST_VIOLATION"）；走 confirm 端点时，
     audit 应至少 1 行 ``failed_reason`` 非空
  c) ``MODEL_BASE_URL=http://127.0.0.1:1``（不可达）端到端跑 upload：状态机不崩、
     不静默改数据、响应 5xx、response detail 含 model_unreachable 标识
  d) ``TemplateVersionMismatchError`` 契约验证：code 字段、HTTP 409 映射、isinstance(AppError)
     （错误类在生产代码中暂未抛出，但契约必须稳定）
  e) 替身 ``adapter.execute`` 模拟 sleep 30 触发 ``HIS_WRITE_TIMEOUT`` → write_rules 抛
     ``WriteFailedError``（code="WRITE_FAILED"）；不允许静默回退
  f) 所有失败路径 audit 至少 1 行 ``failed_reason`` 非空：直接验证 ``log_apply`` 契约
     —— ``result != "applied"`` 时 ``failed_reason`` 为空会抛 ``FieldContractViolationError``；
     失败条目实际写入后扫描 JSONL 必有非空 failed_reason

实现策略：

  * 沿用 ``test_idempotency.py`` 的 compute_fn 计数器模式做 (a)
  * (b) 拆为两个子测试：直接调 ``write_rules`` 断言错误类型 + 走 confirm 端点
    验证 audit failed_reason
  * (c) 在 ``settlement_field`` 模板（已注册）上 monkeypatch ``extract`` 抛
    ``ModelUnreachableError``，模拟模型不可达；不依赖实际网络连接
  * (d) 直接对 ``TemplateVersionMismatchError`` 做白盒断言（生产代码暂未抛）
  * (e) 用 ``MagicMock(spec=HisWriterAdapter)`` 模拟 ``execute`` 抛
    ``WriteFailedError``（带 ``error_type=OperationalError, timeout_used=30.0`` 元数据）
  * (f) 直接调 ``AuditLogger.log_apply`` 验证契约 + 扫描 JSONL 确认失败条目

安全边界：本测试**绝不**触碰任何患者可识别字段；所有数据均为占位符。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from med_policy_parser.audit.audit_log import AuditLogger
from med_policy_parser.errors import (
    AppError,
    FieldContractViolationError,
    ModelUnreachableError,
    TemplateVersionMismatchError,
    WhitelistViolationError,
    WriteFailedError,
    http_status_for,
)
from med_policy_parser.his_writer.adapter import HisWriterAdapter
from med_policy_parser.his_writer.idempotent_write import write_rules
from med_policy_parser.pipeline.idempotency import load_or_compute
from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import reset_event_bus


# ---------------------------------------------------------------------------
# (a) idempotency.load_or_compute 同 key 10 次 → compute_fn 只算 1 次
# ---------------------------------------------------------------------------


def test_load_or_compute_same_key_10_times_calls_compute_once(
    tmp_path: Path,
) -> None:
    """同 (key) 调 10 次 → compute_fn 调用计数 == 1；首个 hit=False，其余 9 个 hit=True。

    这是「同一份 PDF 用同一份模板重传 10 次」的真实场景：必须保证不重复抽取。
    """
    cache_db = tmp_path / "extractions.sqlite"
    key = "0" * 64  # 64 字符占位 key（任意非空串即可）

    counter = {"n": 0}

    def compute_fn() -> dict[str, str]:
        counter["n"] += 1
        return {"marker": "called", "key_echo": key[:8]}

    results: list[tuple[dict[str, str], bool]] = []
    for _ in range(10):
        result, hit = load_or_compute(key, compute_fn, db_path=cache_db)
        results.append((result, hit))

    # 关键断言：compute_fn 只被调用 1 次
    assert counter["n"] == 1, (
        f"compute_fn 应只调 1 次，实际 {counter['n']} 次"
    )

    # 第一个 hit=False（写库），后 9 个 hit=True（命中）
    hit_flags = [hit for _, hit in results]
    assert hit_flags[0] is False, "首次应写库，hit=False"
    assert hit_flags[1:].count(True) == 9, "后 9 次应全部命中，hit=True"
    assert hit_flags.count(False) == 1, "恰好 1 次写库"

    # 10 次返回的 result 内容一致
    first_result = results[0][0]
    assert all(r == first_result for r, _ in results), "缓存命中必须返回同一份 result"


# ---------------------------------------------------------------------------
# (b-1) write_rules 写 his_patient 直接调用：抛 WhitelistViolationError
# ---------------------------------------------------------------------------


def _make_stub_adapter(tmp_path: Path) -> HisWriterAdapter:
    """构造一个 sqlite stub HisWriterAdapter（与 confirm 端点同口径）。"""
    from med_policy_parser.config import Config

    cfg = Config(
        model_base_url="http://stub-model.local/v1",
        model_api_key="sk-test-no-real-call",
        model_name="stub-model",
        model_timeout=30.0,
        model_max_retries=2,
        his_db_url=f"sqlite:///{tmp_path}/his_stub.db",
        his_db_user="stub",
        his_db_password="stub",
        his_write_timeout=30.0,
        upload_max_bytes=50 * 1024 * 1024,
        audit_log_dir=str(tmp_path / "audit"),
        sse_heartbeat_seconds=15.0,
    )
    # 触发 is_stub 走 SQLite 路径
    return HisWriterAdapter(config=cfg)


def test_write_rules_his_patient_raises_whitelist_violation(
    tmp_path: Path,
) -> None:
    """write_rules 写 ``his_patient``（不在白名单）→ 抛 ``WhitelistViolationError``。

    白名单：``{"his_policy_rule", "his_grouper_version", "his_settlement_field"}``。
    ``his_patient`` 不在集合内，``_process_entry`` 内 ``assert_table_allowed`` 即抛
    ``WhitelistViolationError``，被 ``_process_entry`` 捕获并写入 ``per_entry``；当所有
    错误类型相同时，``write_rules`` 重新抛出原 ``WhitelistViolationError``（带合并 context）。
    """
    adapter = _make_stub_adapter(tmp_path)

    bad_entry = {
        "clause_no": "C-001",
        "grouper_version": "CHS-DRG-2025-v1",
        "his_rule_code": "BAD_RULE_X",
        "his_target_table": "his_patient",  # 白名单外 → 必触发
        "target_codes": ["<EXAMPLE_DRG>"],
    }

    with pytest.raises(WhitelistViolationError) as exc_info:
        write_rules(
            adapter=adapter,
            tri_link_entries=[bad_entry],
            pdf_sha256="0" * 64,
            template_version="2025-v1",
            confirm_user="supervisor_test",
        )

    # 错误码必须是白名单违例
    assert exc_info.value.code == "WHITELIST_VIOLATION"
    # HTTP 映射 403
    assert http_status_for("WHITELIST_VIOLATION") == 403
    # context 必须含 per_entry 列表（write_rules 重新抛出时合并）
    ctx = exc_info.value.context or {}
    assert "per_entry" in ctx, f"merged context 缺少 per_entry: {ctx}"
    # per_entry 中第一条应是 error + failed_reason
    per_entry = ctx["per_entry"]
    assert per_entry[0]["status"] == "error"
    assert per_entry[0]["error_code"] == "WHITELIST_VIOLATION"
    assert per_entry[0]["failed_reason"], "per_entry[0].failed_reason 必须非空"
    # 数据库不应有任何规则被写入（白名单外被拒）
    assert not (tmp_path / "his_stub.db").exists() or _count_rules(
        adapter
    ) == 0, "白名单外不写库"


def _count_rules(adapter: HisWriterAdapter) -> int:
    """统计 his_stub 库中已写入的规则数（仅供测试断言）。"""
    from sqlalchemy import text  # type: ignore[import-untyped]

    with adapter.engine.connect() as conn:
        try:
            row = conn.execute(text("SELECT COUNT(*) FROM his_policy_rule")).fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0


# ---------------------------------------------------------------------------
# (b-2) confirm 端点路径：白名单违例 → 403 + audit 含 failed_reason
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    """标准 fixture：env vars + reset_event_bus + TestClient。"""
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


def _build_minimal_pdf_bytes() -> bytes:
    """构造一份最小合法 PDF（脱敏占位）。"""
    from reportlab.pdfgen import canvas

    pdf_path = Path(os.environ.get("TMP", str(Path.home()))) / "minimal_failure.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(pdf_path))
    c.drawString(80, 700, "<EXAMPLE_CLAUSE> failure path sample 1")
    c.drawString(80, 680, "<EXAMPLE_CLAUSE> failure path sample 2")
    c.drawString(80, 660, "<EXAMPLE_CLAUSE> failure path sample 3")
    c.showPage()
    c.save()
    return pdf_path.read_bytes()


def _upload(client: TestClient) -> str:
    """走真实 upload 端点，template_id=violation_negative（已注册，目标码通过 grouper 校验），返回 pdf_sha256。"""
    pdf_bytes = _build_minimal_pdf_bytes()
    files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
    data = {"template_id": "violation_negative", "policy_type": "settlement_field"}
    r = client.post("/api/policies/upload", files=files, data=data)
    assert r.status_code == 200, r.text
    return r.json()["pdf_sha256"]


def _inject_whitelist_violating_tri_link(
    audit_dir: Path, pdf_sha256: str
) -> None:
    """把缓存 SQLite 中该 pdf_sha256 对应行的 tri_link 注入 his_patient（白名单外）。

    触发真实的 ``write_rules`` 白名单校验路径，不依赖 monkeypatch。
    """
    import sqlite3

    cache_db = audit_dir / "cache" / "extractions.sqlite"
    if not cache_db.exists():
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
            # 注入 1 条 his_patient（白名单外）→ 真实 write_rules 会抛 WhitelistViolationError
            payload["tri_link"] = [
                {
                    "clause_no": "C-001",
                    "grouper_version": "CHS-DRG-2025-v1",
                    "his_rule_code": "WHITELIST_TEST_RULE",
                    "his_target_table": "his_patient",
                    "target_codes": ["<EXAMPLE_DRG>"],
                }
            ]
            conn.execute(
                "UPDATE extractions SET result_json = ? WHERE key = ?",
                (json.dumps(payload), key),
            )
            conn.commit()
            break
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


def test_confirm_whitelist_violation_writes_audit_failed_reason(
    client: TestClient, tmp_path: Path
) -> None:
    """confirm 端点：write_rules 抛 WhitelistViolationError → 403 + audit 含 failed_reason。

    完整链路：upload → inject tri_link (his_patient) → confirm → 403 + audit
    ``log_apply(result="failed", failed_reason=...)``。
    """
    pdf_sha = _upload(client)
    _inject_whitelist_violating_tri_link(tmp_path / "audit", pdf_sha)

    resp = client.post(
        f"/api/policies/{pdf_sha}/confirm",
        headers={"X-Confirm-User": "supervisor_whitelist_test"},
    )

    # WhitelistViolationError → 403（ERROR_HTTP_MAP[WHITELIST_VIOLATION]=403）
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "WHITELIST_VIOLATION"
    # response context 必须含 pdf_sha256（不允许静默）
    assert detail["context"].get("pdf_sha256") == pdf_sha

    # audit 至少 1 行 failed_reason 非空
    entries = _scan_audit_for(pdf_sha, tmp_path / "audit")
    failed_entries = [e for e in entries if e.get("result") == "failed"]
    assert failed_entries, f"未找到 result=failed 的 audit 条目: {[e.get('result') for e in entries]}"
    assert failed_entries[0].get("failed_reason"), (
        f"failed 条目缺 failed_reason: {failed_entries[0]}"
    )
    # 必须没有 applied（不允许静默改数据）
    assert not any(e.get("result") == "applied" for e in entries), (
        f"白名单违例后不应出现 applied: {[e.get('result') for e in entries]}"
    )


# ---------------------------------------------------------------------------
# (c) MODEL_BASE_URL=http://127.0.0.1:1 端到端：状态机不崩 + audit 不静默
# ---------------------------------------------------------------------------


def test_upload_model_unreachable_returns_5xx_and_audits_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """模型不可达 → upload 返回 5xx、audit 有失败条目、无静默崩溃。

    upload 路由内部用 ``model_gateway=None`` 走模板确定路径；此处 monkeypatch
    ``SettlementFieldTemplate.extract`` 抛 ``ModelUnreachableError`` 模拟模型失败。
    upload 的 ``except AppError`` 块会写 ``audit.log_transition(to_state='failed', ...)``
    然后重新抛出 → FastAPI AppError handler → 502。
    """
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1")  # 故意不可达
    monkeypatch.setenv("MODEL_API_KEY", "sk-no-real-call")
    monkeypatch.setenv("MODEL_NAME", "stub-model")
    monkeypatch.setenv("HIS_DB_URL", f"sqlite:///{tmp_path}/his_stub.db")
    monkeypatch.setenv("HIS_DB_USER", "stub")
    monkeypatch.setenv("HIS_DB_PASSWORD", "stub")
    monkeypatch.setenv("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))
    monkeypatch.setenv("AUDIT_LOG_DIR", str(tmp_path / "audit"))
    reset_event_bus()

    # monkeypatch ViolationNegativeTemplate.extract 抛 ModelUnreachableError
    from med_policy_parser.templates_engine.violation_negative import (
        ViolationNegativeTemplate,
    )

    def _fake_extract(self: Any, pdf_bytes: bytes, **kwargs: Any) -> dict[str, Any]:
        raise ModelUnreachableError(
            "simulated model unreachable at http://127.0.0.1:1/v1",
            context={
                "base_url": "http://127.0.0.1:1",
                "timeout_used": 30.0,
                "error_type": "ConnectionRefused",
            },
        )

    monkeypatch.setattr(ViolationNegativeTemplate, "extract", _fake_extract)

    app = create_app()
    with TestClient(app) as c:
        pdf_bytes = _build_minimal_pdf_bytes()
        files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
        data = {"template_id": "violation_negative", "policy_type": "settlement_field"}
        r = c.post("/api/policies/upload", files=files, data=data)

        # 5xx（AppError → 502；具体取决于 handler 实现）
        assert 500 <= r.status_code < 600, (
            f"模型不可达应返回 5xx，实际 {r.status_code}: {r.text}"
        )

        # 响应 detail 应包含 model_unreachable / MODEL_UNREACHABLE 标识
        body_text = r.text.lower()
        assert (
            "model_unreachable" in body_text
            or "model unreachable" in body_text
        ), f"响应未提及 model_unreachable: {r.text}"

        # audit 必须有失败条目（upload 路由的 except AppError 块会写 transition log）
        entries = _scan_audit_for_any(tmp_path / "audit")
        assert entries, "audit log 无任何条目（模型失败后 audit 静默）"
        # 至少 1 条失败/transition 记录
        assert any(
            e.get("result") in ("failed", "transition") for e in entries
        ), f"audit 中无失败/transition 条目: {entries}"

        # 不允许 applied
        assert not any(e.get("result") == "applied" for e in entries), (
            "模型不可达后不应出现 applied（系统不应静默假装成功）"
        )


def _scan_audit_for_any(audit_dir: Path) -> list[dict[str, Any]]:
    """扫描 audit_log-*.jsonl 所有条目（不限 pdf_sha256，用于 test (c) 通用检查）。"""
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
            out.append(entry)
    return out


# ---------------------------------------------------------------------------
# (d) TemplateVersionMismatchError 契约（code / HTTP 409 / isinstance AppError）
# ---------------------------------------------------------------------------


def test_template_version_mismatch_error_contract() -> None:
    """``TemplateVersionMismatchError`` 契约：code + HTTP 409 + AppError 继承。

    该错误在生产代码路径中**暂未抛出**（仅作为未来扩展点预留），但其契约
    （code 字符串、HTTP 映射、isinstance AppError）必须稳定，确保未来接入时
    无需修改 HTTP handler。
    """
    err = TemplateVersionMismatchError(
        "template version v1.0 does not match dictionary version v2.0",
        context={"template_version": "v1.0", "dictionary_version": "v2.0"},
    )

    # 必须继承 AppError
    assert isinstance(err, AppError), (
        "TemplateVersionMismatchError 必须继承 AppError 以纳入统一错误处理"
    )

    # code 字段稳定
    assert err.code == "TEMPLATE_VERSION_MISMATCH", (
        f"code 应为 TEMPLATE_VERSION_MISMATCH，实际 {err.code}"
    )

    # HTTP 映射 409（与版本冲突语义一致：conflict）
    assert http_status_for("TEMPLATE_VERSION_MISMATCH") == 409, (
        "TEMPLATE_VERSION_MISMATCH 应映射到 409 Conflict"
    )

    # message 与 context 必须可读
    assert "template version" in err.message.lower()
    assert err.context is not None
    assert err.context.get("template_version") == "v1.0"
    assert err.context.get("dictionary_version") == "v2.0"

    # 二次 raise 同一 code 也应通过契约
    with pytest.raises(TemplateVersionMismatchError) as exc_info:
        raise err
    assert exc_info.value.code == "TEMPLATE_VERSION_MISMATCH"
    assert http_status_for(exc_info.value.code) == 409


# ---------------------------------------------------------------------------
# (e) 替身 adapter.execute 模拟 sleep 30 触发 HIS_WRITE_TIMEOUT → WriteFailedError
# ---------------------------------------------------------------------------


def test_write_rules_timeout_via_stub_adapter_raises_write_failed(
    tmp_path: Path,
) -> None:
    """``adapter.execute`` 模拟 30s sleep 后超时 → write_rules 抛 WriteFailedError。

    真实 HIS 库（生产 Oracle/PostgreSQL）``execute`` 可能因 30s sleep 触发
    ``OperationalError`` 包装为 ``WriteFailedError``。此处用 MagicMock(spec=HisWriterAdapter)
    模拟 ``adapter.execute`` 抛 ``WriteFailedError(error_type='OperationalError',
    timeout_used=30.0)``，验证 write_rules 不会静默改数据且最终抛 WriteFailedError。
    """
    # 构造 MagicMock adapter
    adapter = MagicMock(spec=HisWriterAdapter)
    adapter.execute.side_effect = WriteFailedError(
        "simulated HIS_WRITE_TIMEOUT after sleep 30s",
        context={
            "error_type": "OperationalError",
            "timeout_used": 30.0,
            "is_stub": True,
            "clause_no": "C-001",
        },
    )

    entry = {
        "clause_no": "C-001",
        "grouper_version": "CHS-DRG-2025-v1",
        "his_rule_code": "TIMEOUT_TEST_RULE",
        "his_target_table": "his_policy_rule",  # 白名单内（先过表名校验）
        "target_codes": ["<EXAMPLE_DRG>"],
    }

    with pytest.raises(WriteFailedError) as exc_info:
        write_rules(
            adapter=adapter,
            tri_link_entries=[entry],
            pdf_sha256="0" * 64,
            template_version="2025-v1",
            confirm_user="supervisor_timeout_test",
        )

    # 错误码必须是 WRITE_FAILED
    assert exc_info.value.code == "WRITE_FAILED"
    # HTTP 映射 502（与生产 HIS 不可达语义一致）
    assert http_status_for("WRITE_FAILED") == 502
    # context 应含 per_entry（write_rules 把 per_entry 合并到 context）
    ctx = exc_info.value.context or {}
    per_entry = ctx.get("per_entry") or []
    assert per_entry, f"WriteFailedError context 缺少 per_entry: {ctx}"
    assert per_entry[0]["status"] == "error"
    assert per_entry[0]["error_code"] == "WRITE_FAILED"
    assert per_entry[0]["failed_reason"], "per_entry[0].failed_reason 必须非空"
    # 必须带超时元数据（来自原 adapter.execute 抛出的 WriteFailedError 上下文）
    assert per_entry[0]["failed_reason"] and "30" in per_entry[0]["failed_reason"], (
        f"per_entry[0].failed_reason 应含 30s 时长信息: {per_entry[0]['failed_reason']}"
    )

    # adapter.execute 必须被调至少 1 次
    assert adapter.execute.call_count >= 1, "adapter.execute 应被调用过"


# ---------------------------------------------------------------------------
# (f) 所有失败路径 audit 至少 1 行 failed_reason 非空：log_apply 契约 + 扫描
# ---------------------------------------------------------------------------


def test_log_apply_contract_requires_failed_reason_for_failure(
    tmp_path: Path,
) -> None:
    """``log_apply`` 契约：``result != 'applied'`` 时 ``failed_reason`` 空 → 抛错。

    这是 (f) 的结构保证：审计层不允许失败条目以空 failed_reason 落盘。
    """
    audit = AuditLogger(log_dir=str(tmp_path / "audit"))

    # 成功路径：result=applied + 空 failed_reason → OK
    audit.log_apply(
        policy_id="POL0001",
        pdf_sha256="a" * 64,
        template_id="settlement_field",
        template_version="2025-v1",
        apply_ts="2026-10-15T10:00:00+00:00",
        result="applied",
        failed_reason="",
        clause_count=1,
        mapping_count=1,
        confirm_user="supervisor_a",
        confirm_ts="2026-10-15T10:00:00+00:00",
    )

    # 失败路径：result=failed + 非空 failed_reason → OK
    audit.log_apply(
        policy_id="POL0002",
        pdf_sha256="b" * 64,
        template_id="settlement_field",
        template_version="2025-v1",
        apply_ts="2026-10-15T10:01:00+00:00",
        result="failed",
        failed_reason="write_rules 抛 WhitelistViolationError: his_patient 不在白名单",
        clause_count=1,
        mapping_count=1,
        confirm_user="supervisor_b",
        confirm_ts="2026-10-15T10:01:00+00:00",
    )

    # 回退路径：result=rolled_back + 非空 failed_reason → OK
    audit.log_apply(
        policy_id="POL0003",
        pdf_sha256="c" * 64,
        template_id="settlement_field",
        template_version="2025-v1",
        apply_ts="2026-10-15T10:02:00+00:00",
        result="rolled_back",
        failed_reason="HIS_WRITE_TIMEOUT: OperationalError after 30s",
        clause_count=1,
        mapping_count=1,
        confirm_user="supervisor_c",
        confirm_ts="2026-10-15T10:02:00+00:00",
    )

    # 失败路径：result=failed + 空 failed_reason → 必须抛 FieldContractViolationError
    with pytest.raises(FieldContractViolationError):
        audit.log_apply(
            policy_id="POL0004",
            pdf_sha256="d" * 64,
            template_id="settlement_field",
            template_version="2025-v1",
            apply_ts="2026-10-15T10:03:00+00:00",
            result="failed",
            failed_reason="",  # 空 → 契约违例
            clause_count=1,
            mapping_count=1,
            confirm_user="supervisor_d",
            confirm_ts="2026-10-15T10:03:00+00:00",
        )

    # 失败路径：result=rolled_back + 纯空白 failed_reason → 同样抛错
    with pytest.raises(FieldContractViolationError):
        audit.log_apply(
            policy_id="POL0005",
            pdf_sha256="e" * 64,
            template_id="settlement_field",
            template_version="2025-v1",
            apply_ts="2026-10-15T10:04:00+00:00",
            result="rolled_back",
            failed_reason="   ",  # 纯空白 → 契约违例
            clause_count=1,
            mapping_count=1,
            confirm_user="supervisor_e",
            confirm_ts="2026-10-15T10:04:00+00:00",
        )

    # 扫描 JSONL：3 条成功调用必都落盘；失败条目 failed_reason 非空
    jsonl_files = list((tmp_path / "audit").glob("audit_log-*.jsonl"))
    assert jsonl_files, "audit JSONL 文件未生成"
    all_entries: list[dict[str, Any]] = []
    for fp in jsonl_files:
        for line in fp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                all_entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    # 1 条 applied（failed_reason 为空字符串，不是 None）
    applied_entries = [e for e in all_entries if e.get("result") == "applied"]
    assert len(applied_entries) == 1, f"应有 1 条 applied，实际 {len(applied_entries)}"
    assert not (applied_entries[0].get("failed_reason") or "").strip(), (
        "applied 条目不应带 failed_reason"
    )

    # 1 条 failed + 1 条 rolled_back，failed_reason 均非空
    failure_entries = [
        e for e in all_entries if e.get("result") in ("failed", "rolled_back")
    ]
    assert len(failure_entries) == 2, (
        f"应有 2 条失败/回退条目，实际 {len(failure_entries)}"
    )
    for fe in failure_entries:
        assert (fe.get("failed_reason") or "").strip(), (
            f"失败/回退条目 failed_reason 非空: {fe}"
        )
