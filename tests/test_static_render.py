"""tests.test_static_render — T28 验收：浏览器一屏前端（vanilla JS）可被服务渲染。

5 项断言：
a) 根路径 GET / 200，且返回 index.html
b) /static/index.html 200
c) /static/app.js 200
d) /static/style.css 200
e) index.html 关键 DOM 锚点齐备：#upload-zone、#state-badge、#tri-link-table、#sql-preview、#confirm-btn

全部走 FastAPI TestClient + monkeypatch 设置环境变量；不连任何真实 HIS / 模型。
"""

from __future__ import annotations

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
    reset_event_bus()
    app = create_app()
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------------------
# a) GET / 200
# ---------------------------------------------------------------------------


def test_root_serves_index_html(client: TestClient) -> None:
    """根路径 / 返回 200 + text/html；body 含 upload-zone 锚点。"""
    resp = client.get("/")
    assert resp.status_code == 200, f"root 期望 200，实际 {resp.status_code}"
    ct = resp.headers.get("content-type", "")
    assert ct.startswith("text/html"), f"根路径 content-type 应为 text/html，实际 {ct}"
    body = resp.text
    assert "upload-zone" in body, "根路径 HTML 应含 upload-zone 锚点"


# ---------------------------------------------------------------------------
# b) GET /static/index.html 200
# ---------------------------------------------------------------------------


def test_static_index_html_200(client: TestClient) -> None:
    """/static/index.html 200。"""
    resp = client.get("/static/index.html")
    assert resp.status_code == 200, f"/static/index.html 期望 200，实际 {resp.status_code}"
    assert resp.headers.get("content-type", "").startswith("text/html")


# ---------------------------------------------------------------------------
# c) GET /static/app.js 200
# ---------------------------------------------------------------------------


def test_static_app_js_200(client: TestClient) -> None:
    """/static/app.js 200 且 Content-Type 为 JS。"""
    resp = client.get("/static/app.js")
    assert resp.status_code == 200, f"/static/app.js 期望 200，实际 {resp.status_code}"
    ct = resp.headers.get("content-type", "")
    # Starlette StaticFiles 给 JS 的 content-type 通常为 application/javascript
    assert "javascript" in ct or "text/javascript" in ct, f"app.js content-type 异常：{ct}"
    body = resp.text
    # 关键 API 引用齐备
    assert "EventSource" in body, "app.js 缺 EventSource SSE 订阅"
    assert "/api/policies/upload" in body, "app.js 缺 upload endpoint"
    assert "/confirm" in body, "app.js 缺 confirm endpoint"
    assert "/sql-preview" in body, "app.js 缺 sql-preview endpoint"
    assert "/export" in body, "app.js 缺 export endpoint"


# ---------------------------------------------------------------------------
# d) GET /static/style.css 200
# ---------------------------------------------------------------------------


def test_static_style_css_200(client: TestClient) -> None:
    """/static/style.css 200。"""
    resp = client.get("/static/style.css")
    assert resp.status_code == 200, f"/static/style.css 期望 200，实际 {resp.status_code}"
    ct = resp.headers.get("content-type", "")
    assert "css" in ct, f"style.css content-type 异常：{ct}"
    body = resp.text
    # 三档关键类齐备
    assert ".upload-zone" in body, "style.css 缺 .upload-zone"
    assert ".btn-primary" in body, "style.css 缺 .btn-primary"
    assert ".badge-state-ok" in body, "style.css 缺绿色徽章 .badge-state-ok"
    assert ".badge-state-warn" in body, "style.css 缺黄色徽章 .badge-state-warn"
    assert ".badge-state-bad" in body, "style.css 缺红色徽章 .badge-state-bad"
    # 响应式
    assert "@media" in body, "style.css 缺响应式 @media 规则"


# ---------------------------------------------------------------------------
# e) HTML 关键 DOM 锚点齐备
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "anchor",
    [
        ("upload-zone",     "拖拽区"),
        ("state-badge",     "当前状态徽章"),
        ("tri-link-table",  "三栏对照表"),
        ("sql-preview",     "SQL 预览"),
        ("confirm-btn",     "主管点确认落库按钮"),
    ],
)
def test_index_html_has_required_anchors(client: TestClient, anchor: tuple[str, str]) -> None:
    """index.html 必须含 5 个核心 DOM 锚点（按 id="..." 形式断言）。"""
    aid, _label = anchor
    body = client.get("/static/index.html").text
    needle = f'id="{aid}"'
    assert needle in body, f"index.html 缺少锚点 id={aid!r}（按 id 属性形式校验）"
