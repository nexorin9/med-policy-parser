"""``ModelGateway`` 协议兼容性测试（a / b / c / d / e 五场景）。

测试目标
--------

- ``a`` stub ``/v1/chat/completions/ok``：返回 ``(ClauseExtractionResponse, CallMetadata)``，
      ``result_schema_ok=True``，``error_code=None``。
- ``b`` stub ``/v1/chat/completions/bad``：响应体合法但 ``content`` 不匹配
      ``ClauseExtractionResponse`` → ``ModelSchemaMismatchError``。
- ``c`` 不可达 URL（``http://127.0.0.1:1``，无服务监听）→ ``ModelUnreachableError``。
- ``d`` stub ``/v1/chat/completions/rate_limited`` 始终 429；``max_retries=2``
      走满退避后抛 ``ModelUnreachableError``。
- ``e`` metadata 字段完整性：``latency_ms >= 0``、``model_id`` /
      ``prompt_tokens`` / ``completion_tokens`` 都被正确回填。

约束
----

- ``pyproject.toml`` 已设 ``asyncio_mode = "auto"``，故 async test 函数
  **无需** ``@pytest.mark.asyncio`` 装饰器。
- stub server 启动在子线程里跑 ``uvicorn``，跑在空闲端口；测试用
  ``gw._endpoint = lambda: ...`` 覆盖路径，避免修改生产代码。
- 唯一硬红线：不落任何患者可识别明细。
"""

from __future__ import annotations

import socket
import threading
import time

import pytest
import uvicorn

from med_policy_parser.errors import (
    ModelSchemaMismatchError,
    ModelUnreachableError,
)
from med_policy_parser.model_gateway import (
    CallMetadata,
    ClauseExtractionResponse,
    ModelGateway,
)

# stub_openai_server 与测试同目录；pytest 的 testpaths 已将 tests/ 加入 sys.path，
# 故用平铺 import（不需 tests/__init__.py）。
import stub_openai_server as _stub_module  # noqa: E402

app = _stub_module.app


# ---------------------------------------------------------------------------
# stub server fixture（子线程 + uvicorn）
# ---------------------------------------------------------------------------


def _find_free_port() -> int:
    """从 OS 拿一个空闲端口（测试用）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _StubServer:
    """封装 uvicorn 服务端进程（线程内跑）。"""

    def __init__(self) -> None:
        self.port: int = _find_free_port()
        self._config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            lifespan="off",
        )
        self._server = uvicorn.Server(self._config)
        self._thread = threading.Thread(
            target=self._server.run, name="stub-uvicorn", daemon=True
        )

    def start(self) -> None:
        self._thread.start()
        # 等服务就绪（最长 3s）
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("stub server failed to start within 3s")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture
def stub_server() -> _StubServer:
    server = _StubServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _make_gw(
    *,
    base_url: str,
    mode: str | None,
    max_retries: int = 0,
    timeout: float = 5.0,
) -> ModelGateway:
    """建一个 ModelGateway，并按需把 ``_endpoint`` 改写到 stub 的子路径。

    ``mode=None`` 时保留默认 ``/v1/chat/completions``（用于 c 测试的不可达 URL）。
    """
    gw = ModelGateway(
        base_url=base_url,
        api_key="sk-stub-test-key",
        model="med-policy-parser",
        timeout=timeout,
        max_retries=max_retries,
    )
    if mode is not None:
        gw._endpoint = lambda m=mode: f"{base_url}/v1/chat/completions/{m}"
    return gw


# 测试输入：单条 user message，response_schema 用 ClauseExtractionResponse
_SAMPLE_MESSAGES = [{"role": "user", "content": "请抽取以下条款"}]


# ---------------------------------------------------------------------------
# a) /ok → 返回 (parsed_obj, CallMetadata)，result_schema_ok=True
# ---------------------------------------------------------------------------


async def test_a_stub_server_ok_returns_parsed_and_metadata(stub_server: _StubServer) -> None:
    """stub /ok 路径：合法 JSON content → chat() 返回 ClauseExtractionResponse + metadata。"""
    base = f"http://127.0.0.1:{stub_server.port}"
    gw = _make_gw(base_url=base, mode="ok", timeout=5.0)
    async with gw:
        parsed, meta = await gw.chat(_SAMPLE_MESSAGES, ClauseExtractionResponse)

    # 解析结果：应是 ClauseExtractionResponse 实例
    assert isinstance(parsed, ClauseExtractionResponse)
    assert parsed.clause_no == "settlement_field_basic_info_p1_1"
    assert parsed.his_target_table == "his_settlement_field"
    assert parsed.grouper_version == "2025-v1"
    assert parsed.target_codes == ["FIELD_DATA_START_DATE"]
    # metadata 字段
    assert isinstance(meta, CallMetadata)
    assert meta.result_schema_ok is True
    assert meta.error_code is None
    assert meta.model_id == "med-policy-parser"
    assert meta.prompt_tokens == 120
    assert meta.completion_tokens == 18


# ---------------------------------------------------------------------------
# b) /bad → content 不匹配 response_schema → ModelSchemaMismatchError
# ---------------------------------------------------------------------------


async def test_b_stub_server_bad_raises_schema_mismatch(stub_server: _StubServer) -> None:
    """stub /bad 路径：content 故意不通过校验 → ModelSchemaMismatchError。"""
    base = f"http://127.0.0.1:{stub_server.port}"
    gw = _make_gw(base_url=base, mode="bad", timeout=5.0)
    async with gw:
        with pytest.raises(ModelSchemaMismatchError) as exc_info:
            await gw.chat(_SAMPLE_MESSAGES, ClauseExtractionResponse)

    err = exc_info.value
    assert err.code == "MODEL_SCHEMA_MISMATCH"
    # context 应含 error_type / error / content_preview
    ctx = err.context or {}
    assert "error" in ctx
    assert "content_preview" in ctx


# ---------------------------------------------------------------------------
# c) 不可达 URL → ModelUnreachableError
# ---------------------------------------------------------------------------


async def test_c_invalid_url_raises_unreachable() -> None:
    """127.0.0.1:1 没有服务监听 → connect 失败 → ModelUnreachableError。"""
    gw = _make_gw(
        base_url="http://127.0.0.1:1", mode=None, max_retries=0, timeout=1.0
    )
    async with gw:
        with pytest.raises(ModelUnreachableError) as exc_info:
            await gw.chat(_SAMPLE_MESSAGES, ClauseExtractionResponse)

    err = exc_info.value
    assert err.code == "MODEL_UNREACHABLE"
    ctx = err.context or {}
    # error_type 应为 httpx 异常类名。Windows 上 127.0.0.1:1 端口偶有 tcpmux
    # 在 LISTEN，连上后无人应答，因此 gateway 抛 ReadTimeout；其它平台
    # 多为 ConnectError / ConnectTimeout。三类都视为"不可达"。
    assert "error_type" in ctx
    assert ctx["error_type"] in {
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "TimeoutException",
    }


# ---------------------------------------------------------------------------
# d) /rate_limited + max_retries=2 → 重试用尽 → ModelUnreachableError
# ---------------------------------------------------------------------------


async def test_d_429_after_max_retries_raises_unreachable(stub_server: _StubServer) -> None:
    """stub /rate_limited 始终 429；max_retries=2 → 3 次尝试后抛 ModelUnreachableError。"""
    base = f"http://127.0.0.1:{stub_server.port}"
    gw = _make_gw(base_url=base, mode="rate_limited", max_retries=2, timeout=2.0)
    async with gw:
        with pytest.raises(ModelUnreachableError) as exc_info:
            await gw.chat(_SAMPLE_MESSAGES, ClauseExtractionResponse)

    err = exc_info.value
    assert err.code == "MODEL_UNREACHABLE"
    ctx = err.context or {}
    # status_code / attempts 应当被 gateway 回填
    assert ctx.get("status_code") == 429
    assert ctx.get("attempts") == 3  # 1 + max_retries=2


# ---------------------------------------------------------------------------
# e) metadata 字段完整性
# ---------------------------------------------------------------------------


async def test_e_metadata_fields_complete(stub_server: _StubServer) -> None:
    """从 /ok 路径再次验证 CallMetadata 字段全部填充。"""
    base = f"http://127.0.0.1:{stub_server.port}"
    gw = _make_gw(base_url=base, mode="ok", timeout=5.0)
    async with gw:
        _, meta = await gw.chat(_SAMPLE_MESSAGES, ClauseExtractionResponse)

    # 必填字段
    assert isinstance(meta.latency_ms, int)
    assert meta.latency_ms >= 0
    # 字符串模型 ID
    assert isinstance(meta.model_id, str) and meta.model_id
    # token 计数：非负整数
    assert isinstance(meta.prompt_tokens, int) and meta.prompt_tokens >= 0
    assert isinstance(meta.completion_tokens, int) and meta.completion_tokens >= 0
    # 成功路径：result_schema_ok=True / error_code=None
    assert meta.result_schema_ok is True
    assert meta.error_code is None
