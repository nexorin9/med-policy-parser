"""ModelGateway：业务层唯一入口，OpenAI-compatible 单协议。

设计要点
--------

- **业务层不直接 import OpenAI / Anthropic SDK**；本类是协议层的唯一
  HTTP 客户端，后续若切换厂商（vllm / text-generation-inference /
  Azure OpenAI 等）只改本文件。
- **配置全部从环境变量读**（``MODEL_BASE_URL`` / ``MODEL_API_KEY`` /
  ``MODEL_NAME`` / ``MODEL_TIMEOUT`` / ``MODEL_MAX_RETRIES``），缺省走
  ``ConfigMissingError``（code=``CONFIG_MISSING``）fail-fast。
- **结构化输出约束**：``chat(messages, response_schema)`` 把
  ``response_schema.model_json_schema()`` 喂进 ``response_format``，
  上游按 OpenAI-compatible 协议（``/v1/chat/completions``）返回
  ``content`` 字段 JSON 串，gateway 再用 ``response_schema.model_validate_json``
  强校验；校验失败抛 ``ModelSchemaMismatchError``。
- **错误归类**：
    - 429 走 ``max_retries`` 次退避重试，仍 429 抛 ``ModelUnreachableError``。
    - 其它 4xx / 5xx / 超时 / 网络错误 一律 ``ModelUnreachableError``。
    - 响应解析成功但 ``content`` 不匹配 ``response_schema`` 抛
      ``ModelSchemaMismatchError``，并把 ``error_code`` 写入
      ``CallMetadata`` 供审计层回放。

调用契约
--------

::

    async with ModelGateway() as gw:
        parsed, meta = await gw.chat(messages=[...], response_schema=MySchema)
        # parsed: MySchema 实例；meta: CallMetadata（必含 latency_ms / result_schema_ok）

同步入口（``chat_sync``）专为 CLI / 测试使用：内部跑 ``asyncio.run`` 包裹
``chat``，避免业务层手动管理事件循环。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from ..config import _opt, _require
from ..errors import (
    ConfigMissingError,
    ModelSchemaMismatchError,
    ModelUnreachableError,
)
from .schemas import (
    CallMetadata,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatResponseFormat,
    ChatUsage,
)

T = TypeVar("T", bound=BaseModel)


# ---------------------------------------------------------------------------
# 默认值常量（与 Config 保持一致；本类独立可测，不强制 import Config 实例）
# ---------------------------------------------------------------------------

DEFAULT_MODEL_NAME = "med-policy-parser"
DEFAULT_MODEL_TIMEOUT = 30.0
DEFAULT_MODEL_MAX_RETRIES = 2

# 退避基线（秒）：429 重试时按 attempt 序号指数退避，避免雪崩。
_RETRY_BACKOFF_BASE = 0.5


# ---------------------------------------------------------------------------
# 内部工具：环境变量读取（与 config.py 风格一致：缺省抛 ConfigMissingError）
# ---------------------------------------------------------------------------


def _read_gateway_config() -> dict[str, Any]:
    """集中读取 gateway 所需的 5 个环境变量。

    任一必填项缺失时 ``_require`` 抛 ``ConfigMissingError``，错误信息含
    ``env_var`` 上下文便于排障。
    """
    return {
        "base_url": _require("MODEL_BASE_URL"),
        "api_key": _require("MODEL_API_KEY"),
        "model": _opt("MODEL_NAME", DEFAULT_MODEL_NAME),
        "timeout": float(_opt("MODEL_TIMEOUT", str(DEFAULT_MODEL_TIMEOUT))),
        "max_retries": int(_opt("MODEL_MAX_RETRIES", str(DEFAULT_MODEL_MAX_RETRIES))),
    }


# ---------------------------------------------------------------------------
# ModelGateway
# ---------------------------------------------------------------------------


class ModelGateway:
    """OpenAI-compatible 协议的 ModelGateway 客户端。

    业务层唯一入口；不直接 import OpenAI / Anthropic SDK。
    协议参考：``POST {base_url}/v1/chat/completions``，body 形如
    ``{model, messages, temperature, response_format={type:'json_schema', schema:...}}``。
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> None:
        # 若调用方未显式传入，走环境变量；任一必填项缺省时 _require 抛 ConfigMissingError。
        self.base_url = (base_url or _require("MODEL_BASE_URL")).rstrip("/")
        self.api_key = api_key if api_key is not None else _require("MODEL_API_KEY")
        self.model = model or _opt("MODEL_NAME", DEFAULT_MODEL_NAME)
        # timeout / max_retries 允许空字符串（视为未设）→ 走默认
        raw_timeout = timeout if timeout is not None else float(
            _opt("MODEL_TIMEOUT", str(DEFAULT_MODEL_TIMEOUT))
        )
        raw_retries = max_retries if max_retries is not None else int(
            _opt("MODEL_MAX_RETRIES", str(DEFAULT_MODEL_MAX_RETRIES))
        )
        if raw_timeout <= 0:
            raise ConfigMissingError(
                "MODEL_TIMEOUT must be > 0",
                context={"env_var": "MODEL_TIMEOUT", "got": raw_timeout},
            )
        if raw_retries < 0:
            raise ConfigMissingError(
                "MODEL_MAX_RETRIES must be >= 0",
                context={"env_var": "MODEL_MAX_RETRIES", "got": raw_retries},
            )
        self.timeout: float = raw_timeout
        self.max_retries: int = raw_retries

    # ------------------------------------------------------------------ 上下文

    async def __aenter__(self) -> "ModelGateway":
        # 默认接 HTTP/1.1；如未来需要 HTTP/2 可在此切换 transport。
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "med-policy-parser/0.1 (ModelGateway)",
            },
        )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        client = getattr(self, "_client", None)
        if client is not None:
            await client.aclose()
            self._client = None  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ 协议

    def _build_request(
        self,
        messages: list[dict[str, str]],
        response_schema: type[T],
        *,
        request_id: str | None = None,
    ) -> ChatRequest:
        """组装 ChatRequest：messages + response_format(json_schema)。"""
        chat_messages = [
            ChatMessage(role=m["role"], content=m["content"]) for m in messages
        ]
        json_schema = response_schema.model_json_schema()
        req = ChatRequest(
            model=self.model,
            messages=chat_messages,
            temperature=0.0,
            response_format=ChatResponseFormat(
                type="json_schema",
                schema_=json_schema,
            ),
            request_id=request_id or str(uuid.uuid4()),
        )
        return req

    def _endpoint(self) -> str:
        return f"{self.base_url}/v1/chat/completions"

    async def _post_once(
        self, payload: dict[str, Any]
    ) -> httpx.Response:
        """发一次 POST。401 / 403 / 404 / 5xx / 超时 / 网络错误 → ModelUnreachableError。"""
        try:
            resp = await self._client.post(self._endpoint(), json=payload)  # type: ignore[union-attr]
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as e:
            raise ModelUnreachableError(
                f"model gateway network error: {type(e).__name__}: {e}",
                context={"error_type": type(e).__name__, "error": str(e)},
            ) from e
        # 4xx-非 429 / 5xx：直接判不可达
        if resp.status_code == 429:
            return resp  # 由上层决定是否重试
        if 400 <= resp.status_code < 600:
            # 截取 body 摘要（避免超长堆栈污染日志）
            body_preview = (resp.text or "")[:512]
            raise ModelUnreachableError(
                f"model gateway returned status {resp.status_code}",
                context={
                    "status_code": resp.status_code,
                    "body_preview": body_preview,
                },
            )
        return resp

    # ------------------------------------------------------------------ 公开 API

    async def chat(
        self,
        messages: list[dict[str, str]],
        response_schema: type[T],
    ) -> tuple[T, CallMetadata]:
        """结构化 chat：返回 ``(parsed_obj, CallMetadata)``。

        失败语义：
            - 上游 4xx-非 429 / 5xx / 超时 / 网络错误：``ModelUnreachableError``
            - 429 连续 ``max_retries`` 次仍失败：``ModelUnreachableError``
            - 响应 ``content`` 不匹配 ``response_schema``：``ModelSchemaMismatchError``
        """
        # 输入校验：消息列表非空
        if not messages:
            raise ModelUnreachableError(
                "messages must be a non-empty list",
                context={"error": "empty_messages"},
            )
        if not (isinstance(response_schema, type) and issubclass(response_schema, BaseModel)):
            raise ModelUnreachableError(
                "response_schema must be a pydantic BaseModel subclass",
                context={"got_type": type(response_schema).__name__},
            )

        # 客户端由 __aenter__ 建立；如未用 async with 则懒构造（确保错误码仍是 CONFIG_MISSING / 不可达）
        client = getattr(self, "_client", None)
        if client is None:
            # 兜底：内部用一次性的 client 走完调用，结束自动关闭
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout),
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "med-policy-parser/0.1 (ModelGateway)",
                },
            ) as tmp:
                self._client = tmp  # type: ignore[attr-defined]
                return await self._do_chat(messages, response_schema)
        return await self._do_chat(messages, response_schema)

    async def _do_chat(
        self,
        messages: list[dict[str, str]],
        response_schema: type[T],
    ) -> tuple[T, CallMetadata]:
        request = self._build_request(messages, response_schema)
        # ``by_alias=True`` 让 ChatResponseFormat 输出 ``schema`` 字段，匹配 OpenAI-compatible 协议。
        payload = request.model_dump(by_alias=True, exclude_none=True)

        last_error: ModelUnreachableError | None = None
        attempts = self.max_retries + 1  # 首次 + 重试次数
        start = time.perf_counter()
        for attempt in range(attempts):
            try:
                resp = await self._post_once(payload)
            except ModelUnreachableError as e:
                last_error = e
                if attempt < attempts - 1:
                    # 退避：第 N 次重试前等 _RETRY_BACKOFF_BASE * (attempt+1)
                    await asyncio.sleep(_RETRY_BACKOFF_BASE * (attempt + 1))
                    continue
                latency_ms = int((time.perf_counter() - start) * 1000)
                raise ModelUnreachableError(
                    f"model gateway unreachable after {attempts} attempts: {e.message}",
                    context={
                        **e.context,
                        "attempts": attempts,
                        "latency_ms": latency_ms,
                    },
                ) from e
            # 429：判重试
            if resp.status_code == 429:
                last_error = ModelUnreachableError(
                    "model gateway returned 429 (rate limited)",
                    context={"status_code": 429, "attempt": attempt},
                )
                if attempt < attempts - 1:
                    await asyncio.sleep(_RETRY_BACKOFF_BASE * (attempt + 1))
                    continue
                # 用尽重试：抛不可达
                latency_ms = int((time.perf_counter() - start) * 1000)
                raise ModelUnreachableError(
                    f"model gateway still 429 after {attempts} attempts",
                    context={
                        "status_code": 429,
                        "attempts": attempts,
                        "latency_ms": latency_ms,
                    },
                )

            # 200 OK：解析响应
            try:
                resp_json = resp.json()
            except (ValueError, json_module_error()) as e:
                # 响应不是合法 JSON
                latency_ms = int((time.perf_counter() - start) * 1000)
                raise ModelSchemaMismatchError(
                    f"model gateway returned non-JSON body: {e}",
                    context={
                        "error_type": "non_json_response",
                        "latency_ms": latency_ms,
                        "body_preview": (resp.text or "")[:512],
                    },
                ) from e

            try:
                chat_resp = ChatResponse.model_validate(resp_json)
            except Exception as e:  # pydantic.ValidationError 等
                latency_ms = int((time.perf_counter() - start) * 1000)
                raise ModelSchemaMismatchError(
                    f"ChatResponse schema mismatch: {e}",
                    context={
                        "error_type": type(e).__name__,
                        "error": str(e),
                        "latency_ms": latency_ms,
                    },
                ) from e

            # 强校验 content 字段匹配 response_schema
            try:
                parsed_obj = response_schema.model_validate_json(chat_resp.content)
            except Exception as e:
                latency_ms = int((time.perf_counter() - start) * 1000)
                raise ModelSchemaMismatchError(
                    f"response_schema validation failed: {e}",
                    context={
                        "error_type": type(e).__name__,
                        "error": str(e),
                        "model_id": chat_resp.model,
                        "latency_ms": latency_ms,
                        "content_preview": (chat_resp.content or "")[:512],
                    },
                ) from e

            # 成功
            latency_ms = int((time.perf_counter() - start) * 1000)
            usage = chat_resp.usage or ChatUsage(
                prompt_tokens=0, completion_tokens=0, total_tokens=0
            )
            metadata = CallMetadata(
                model_id=chat_resp.model,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                latency_ms=latency_ms,
                result_schema_ok=True,
                error_code=None,
            )
            return parsed_obj, metadata

        # 理论上不可达（for 循环内已 raise 或 return），兜底
        latency_ms = int((time.perf_counter() - start) * 1000)
        if last_error is not None:
            raise ModelUnreachableError(
                f"model gateway unreachable: {last_error.message}",
                context={**last_error.context, "latency_ms": latency_ms},
            ) from last_error
        raise ModelUnreachableError(
            "model gateway unreachable (no attempts made)",
            context={"latency_ms": latency_ms},
        )

    def chat_sync(
        self,
        messages: list[dict[str, str]],
        response_schema: type[T],
    ) -> tuple[T, CallMetadata]:
        """同步入口：CLI / 测试场景使用。"""
        return asyncio.run(self.chat(messages, response_schema))


# ---------------------------------------------------------------------------
# 辅助：避免顶层 import json（减少循环依赖风险）
# ---------------------------------------------------------------------------


def json_module_error() -> type[Exception]:
    """``json.JSONDecodeError`` 类型的延迟获取。"""
    import json as _json

    return _json.JSONDecodeError


__all__ = ["ModelGateway"]
