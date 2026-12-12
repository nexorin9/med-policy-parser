"""``GET /api/policies/{pdf_sha256}/events`` SSE 端点测试。

覆盖 4 个场景：

  a) 订阅有效 pdf_sha256 SSE 流 5s 内收到至少 2 条 state 跃迁事件
  b) 失效 pdf_sha256 订阅 SSE 返回 404
  c) 客户端断开不抛异常（订阅自动清理）
  d) 心跳事件格式为 ``event: heartbeat`` 后紧跟 ``data: <json>``

实现策略：

  * 真实 ``uvicorn.Server`` 在后台线程运行（``TestClient`` / ``httpx`` 的
    ASGITransport 会缓冲整个响应体，``StreamingResponse`` 永不完成，
    故不能用 TestClient 测试 SSE）。
  * 自定义 ``loop_factory`` 通过 ``config.loop`` 注入，把 uvicorn 的事件
    循环句柄保存到 holder，测试线程通过 ``asyncio.run_coroutine_threadsafe``
    把 ``bus.publish_async`` 投递到该 loop（同 loop 的 ``Queue.put_nowait``
    wakeup 才能让 SSE 消费者收到事件）。
  * 同步 HTTP 走 ``requests``；SSE 字节流走 ``requests.get(stream=True)`` +
    ``iter_lines()``，对 bytes 行做 ``b'data: '`` / ``b'event: heartbeat'``
    字节前缀匹配。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest
import requests
import uvicorn

from med_policy_parser.web.app import create_app
from med_policy_parser.web.sse import get_event, reset_event_bus


# ---------------------------------------------------------------------------
# 真实 uvicorn 后台服务 fixture
# ---------------------------------------------------------------------------


class _UvicornRunner:
    """把 create_app() 包装成后台线程的 uvicorn.Server，并把 loop 暴露给测试。"""

    def __init__(self, env: dict[str, str], audit_dir: Path) -> None:
        for k, v in env.items():
            os.environ[k] = v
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
        self.loop_holder: dict[str, asyncio.AbstractEventLoop | None] = {
            "loop": None
        }
        self._thread: threading.Thread | None = None
        self._server: uvicorn.Server | None = None

    @staticmethod
    def _free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _loop_factory(self, use_subprocess: bool = False) -> asyncio.AbstractEventLoop:
        loop = asyncio.new_event_loop()
        self.loop_holder["loop"] = loop
        return loop

    def start(self) -> None:
        config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            lifespan="on",
        )
        config.loop = self._loop_factory

        class _NoSignalServer(uvicorn.Server):
            def install_signal_handlers(self) -> None:  # noqa: D401
                return

        self._server = _NoSignalServer(config=config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        # 等 loop 出现 + /healthz 200/404
        for _ in range(120):
            if self.loop_holder["loop"] is not None:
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

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        assert self.loop_holder["loop"] is not None, "uvicorn loop not captured"
        return self.loop_holder["loop"]  # type: ignore[return-value]


@pytest.fixture
def sse_server(tmp_path: Path) -> Iterator[_UvicornRunner]:
    """启动真实 uvicorn 后台服务；测试结束关闭。"""
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    runner = _UvicornRunner(env={}, audit_dir=audit_dir)
    runner.start()
    try:
        yield runner
    finally:
        runner.stop()


# ---------------------------------------------------------------------------
# 共享样例 PDF（脱敏占位 — 无任何患者可识别字段）
# ---------------------------------------------------------------------------


def _build_minimal_pdf_bytes(tmp: Path) -> bytes:
    from reportlab.pdfgen import canvas

    pdf_path = tmp / "minimal.pdf"
    c = canvas.Canvas(str(pdf_path))
    c.drawString(80, 700, "<EXAMPLE_CLAUSE> settlement field sample 1")
    c.drawString(80, 680, "<EXAMPLE_CLAUSE> settlement field sample 2")
    c.drawString(80, 660, "<EXAMPLE_CLAUSE> settlement field sample 3")
    c.showPage()
    c.save()
    return pdf_path.read_bytes()


SAMPLE_TEMPLATE_ID = "violation_negative"


def _upload(sse_server: _UvicornRunner, tmp: Path) -> str:
    """通过 HTTP 上传一份最小 PDF，返回 pdf_sha256。"""
    pdf_bytes = _build_minimal_pdf_bytes(tmp)
    files = {"file": ("<EXAMPLE_TEST>.pdf", pdf_bytes, "application/pdf")}
    data = {"template_id": SAMPLE_TEMPLATE_ID, "policy_type": "settlement_field"}
    resp = requests.post(
        f"{sse_server.base_url()}/api/policies/upload",
        files=files,
        data=data,
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["pdf_sha256"]


def _publish_on_loop(
    sse_server: _UvicornRunner, state: str, pdf_sha: str
) -> None:
    """把 ``bus.publish_async`` 投递到 uvicorn loop（同 loop 唤醒 SSE 消费端）。"""
    bus = get_event()

    async def _pub() -> None:
        await bus.publish_async(state, pdf_sha, {})

    fut = asyncio.run_coroutine_threadsafe(_pub(), sse_server.loop)
    fut.result(timeout=2.0)


# ---------------------------------------------------------------------------
# a) 订阅有效 pdf_sha256 SSE 流 5s 内收到至少 2 条 state 跃迁事件
# ---------------------------------------------------------------------------


def test_sse_valid_pdf_receives_state_events_within_5s(
    sse_server: _UvicornRunner, tmp_path: Path
) -> None:
    """订阅有效 pdf_sha256 后 5s 内收到至少 2 条 state 跃迁事件。"""
    pdf_sha = _upload(sse_server, tmp_path)

    with requests.get(
        f"{sse_server.base_url()}/api/policies/{pdf_sha}/events",
        stream=True,
        timeout=5,
    ) as resp:
        assert resp.status_code == 200, resp.text

        # 在订阅已经建立后再发布（确保 publish 走同 loop 后能被消费端 await 到）
        bus = get_event()
        deadline_ready = time.time() + 2.0
        while (
            bus.subscriber_count(pdf_sha) == 0 and time.time() < deadline_ready
        ):
            time.sleep(0.05)
        assert bus.subscriber_count(pdf_sha) >= 1, (
            f"no active subscriber; got {bus.subscriber_count(pdf_sha)}"
        )

        _publish_on_loop(sse_server, "mapped", pdf_sha)
        _publish_on_loop(sse_server, "awaiting_confirm", pdf_sha)

        received: list[bytes] = []
        state_count = 0
        deadline = time.time() + 5.0
        for line in resp.iter_lines():
            if not line:
                continue
            received.append(line)
            if line.startswith(b"data: ") and b'"state":' in line:
                state_count += 1
                if state_count >= 2:
                    break
            if time.time() > deadline:
                break

    assert state_count >= 2, (
        f"expected >=2 state events within 5s, got {state_count}; "
        f"first 30 lines: {received[:30]}"
    )


# ---------------------------------------------------------------------------
# b) 失效 pdf_sha256 订阅 SSE 返回 404
# ---------------------------------------------------------------------------


def test_sse_unknown_pdf_sha256_returns_404(sse_server: _UvicornRunner) -> None:
    """格式合法但流水线中不存在的 pdf_sha256 -> 404。"""
    fake = "0" * 64
    resp = requests.get(
        f"{sse_server.base_url()}/api/policies/{fake}/events", timeout=3
    )
    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_POLICY"
    assert detail["context"]["pdf_sha256"] == fake


def test_sse_malformed_pdf_sha256_returns_404(sse_server: _UvicornRunner) -> None:
    """格式非 64 hex 字符 -> 404。"""
    resp = requests.get(
        f"{sse_server.base_url()}/api/policies/not-a-sha256/events", timeout=3
    )
    assert resp.status_code == 404, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "UNKNOWN_POLICY"


# ---------------------------------------------------------------------------
# c) 客户端断开不抛异常 + 订阅被自动清理
# ---------------------------------------------------------------------------


def test_sse_client_disconnect_does_not_raise(
    sse_server: _UvicornRunner, tmp_path: Path
) -> None:
    """消费端中断 SSE 流，EventBus 应自动清理订阅。"""
    pdf_sha = _upload(sse_server, tmp_path)
    bus = get_event()

    with requests.get(
        f"{sse_server.base_url()}/api/policies/{pdf_sha}/events",
        stream=True,
        timeout=5,
    ) as resp:
        assert resp.status_code == 200
        deadline = time.time() + 2.0
        while bus.subscriber_count(pdf_sha) == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert bus.subscriber_count(pdf_sha) >= 1
        for _line in resp.iter_lines():
            break  # 读一行立刻退出 with 块 → 客户端断开

    deadline = time.time() + 2.0
    while bus.subscriber_count(pdf_sha) > 0 and time.time() < deadline:
        time.sleep(0.05)

    assert bus.subscriber_count(pdf_sha) == 0, (
        f"subscriber leak: still {bus.subscriber_count(pdf_sha)} active"
    )


# ---------------------------------------------------------------------------
# d) 心跳事件格式为 event: heartbeat + 紧跟 data: <json>
# ---------------------------------------------------------------------------


def test_sse_heartbeat_event_format(
    sse_server: _UvicornRunner, tmp_path: Path
) -> None:
    """心跳事件以 ``event: heartbeat`` 开头，紧跟 ``data: <json>`` 行。"""
    pdf_sha = _upload(sse_server, tmp_path)

    received: list[bytes] = []
    heartbeat_idx: int | None = None
    deadline = time.time() + 3.0
    with requests.get(
        f"{sse_server.base_url()}/api/policies/{pdf_sha}/events",
        stream=True,
        timeout=5,
    ) as resp:
        assert resp.status_code == 200
        for line in resp.iter_lines():
            received.append(line)
            if heartbeat_idx is None and line.startswith(b"event: heartbeat"):
                heartbeat_idx = len(received) - 1
                # 紧跟的下一行（data: {...}）可能在另一个 iter chunk；继续读直到拿到
                continue
            if heartbeat_idx is not None:
                # 已经记下心跳位置，等拿到非空 data 行就停
                if line.startswith(b"data: "):
                    break
            if time.time() > deadline:
                break

    assert heartbeat_idx is not None, (
        f"no heartbeat event in stream within 3s; first 20 lines: {received[:20]}"
    )

    assert heartbeat_idx + 1 < len(received), (
        f"no data line after heartbeat: {received}"
    )
    data_line = received[heartbeat_idx + 1]
    assert data_line.startswith(b"data: "), (
        f"expected data: after event: heartbeat, got: {data_line!r}"
    )
    payload = json.loads(data_line[len(b"data: "):].decode("utf-8"))
    assert "ts" in payload and isinstance(payload["ts"], (int, float))
