"""本地 OpenAI-compatible 协议 stub server（FastAPI）。

仅供 ``tests/test_model_gateway.py`` 单测使用；不在生产代码路径里出现。

暴露的路由（位于 ``/v1/chat/completions/<mode>``）：

  - ``/ok``             → 合法 ``ChatResponse``；``content`` 是符合
                          ``ClauseExtractionResponse`` 的 JSON 串。
  - ``/bad``            → 合法 ``ChatResponse``；``content`` 是**不**匹配
                          ``ClauseExtractionResponse`` 的 JSON 串（空
                          ``clause_no`` + 多余字段），触发
                          ``ModelSchemaMismatchError``。
  - ``/slow``           → 异步 sleep 30s，触发 ``MODEL_TIMEOUT`` 超时。
  - ``/rate_limited``   → 始终 429（测试重试耗尽）。
  - ``/server_error``   → 始终 500（测试不可达路径）。
  - ``/non_json``       → 响应体不是合法 JSON（测试 schema 错乱）。

使用方式：测试用 ``uvicorn`` 在一个空闲端口起这个 app，再让
``ModelGateway`` 的 ``_endpoint()`` 指向 ``/v1/chat/completions/<mode>``。
"""

from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(title="OpenAI-compatible stub (test only)")


# ---------------------------------------------------------------------------
# 合法响应模板（与 model_gateway.schemas.ChatResponse 对齐）
# ---------------------------------------------------------------------------


_VALID_CONTENT = json.dumps(
    {
        "clause_no": "settlement_field_basic_info_p1_1",
        "clause_text": "字段名: 数据起始时间",
        "effective_date": "2025-01-01",
        "scope": "基本信息区",
        "target_codes": ["FIELD_DATA_START_DATE"],
        "grouper_version": "2025-v1",
        "his_target_table": "his_settlement_field",
    },
    ensure_ascii=False,
)

# content 是**不**匹配 ClauseExtractionResponse 的串（空 clause_no + 多余字段）
_BAD_CONTENT = json.dumps(
    {
        "clause_no": "",  # min_length=1 会拒
        "forbidden_extra": "应当被 extra='forbid' 拒掉",
    },
    ensure_ascii=False,
)


def _ok_response(content: str) -> dict:
    """构造一个合法的 OpenAI-compatible ChatResponse 包装。"""
    return {
        "id": "cmpl-stub-001",
        "model": "med-policy-parser",
        "content": content,
        "finish_reason": "stop",
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 18,
            "total_tokens": 138,
        },
    }


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@app.post("/v1/chat/completions/ok")
async def chat_ok() -> dict:
    """合法 JSON；content 可被 ClauseExtractionResponse 校验通过。"""
    return _ok_response(_VALID_CONTENT)


@app.post("/v1/chat/completions/bad")
async def chat_bad() -> dict:
    """合法 ChatResponse 包装；content 故意不匹配 ClauseExtractionResponse。"""
    return _ok_response(_BAD_CONTENT)


@app.post("/v1/chat/completions/slow")
async def chat_slow() -> dict:
    """延迟 30s 触发 MODEL_TIMEOUT。"""
    await asyncio.sleep(30)
    return _ok_response(_VALID_CONTENT)


@app.post("/v1/chat/completions/rate_limited")
async def chat_rate_limited() -> JSONResponse:
    """始终 429；用于测试重试耗尽抛 ModelUnreachableError。"""
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "message": "rate limited (stub)",
                "type": "rate_limit_error",
            }
        },
    )


@app.post("/v1/chat/completions/server_error")
async def chat_server_error() -> JSONResponse:
    """始终 500；测试 5xx 走 ModelUnreachableError。"""
    return JSONResponse(status_code=500, content={"error": "internal server error (stub)"})


@app.post("/v1/chat/completions/non_json")
async def chat_non_json() -> JSONResponse:
    """响应体不是合法 JSON；测试 response 解析失败路径。"""
    # 用 plain text 让 json 解析失败
    from fastapi.responses import PlainTextResponse

    return PlainTextResponse(content="not a valid json body {", status_code=200)


@app.get("/_health")
async def health() -> dict:
    """探活端点（fixture 用）。"""
    return {"status": "ok", "stub": "openai-compatible"}
