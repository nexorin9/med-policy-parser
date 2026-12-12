"""ModelGateway 响应契约（Pydantic v2）。

设计要点
--------

- 业务层只依赖本模块的 BaseModel，不直接耦合 OpenAI / Anthropic SDK。
- 所有 BaseModel 使用 ``model_config = ConfigDict(extra='forbid')``：
  模型多吐一个字段直接 ``ValidationError``，由 gateway 包成
  ``ModelSchemaMismatchError`` 上抛，不静默通过。
- 每条字段加 ``description``，便于 ``model_json_schema()`` 直接喂给
  OpenAI-compatible ``response_format={'type': 'json_schema', 'schema': ...}``。
- 抽取响应（``ClauseExtractionResponse``）与 templates_engine 的
  ``BASE_TEMPLATE_FIELDS`` 对齐：clause_no / effective_date / scope /
  target_codes / grouper_version / his_target_table。缺字段或字段值不合法
  在模板层抛 ``FieldContractViolationError``，schema 层先做结构校验。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# 通用 chat 协议（OpenAI-compatible）
# ---------------------------------------------------------------------------


class ChatMessage(BaseModel):
    """单条 chat 消息（OpenAI-compatible ``messages[]`` 元素）。"""

    model_config = ConfigDict(extra="forbid")

    role: str = Field(
        ...,
        description=(
            "消息角色；OpenAI-compatible 接受 'system' / 'user' / 'assistant' / 'tool'。"
            "本项目固定用 'system' + 'user' 两类。"
        ),
    )
    content: str = Field(
        ...,
        description="消息正文；本项目只走纯文本 prompt，不传多模态。",
    )


class ChatResponseFormat(BaseModel):
    """OpenAI-compatible ``response_format`` 包装。

    喂 ``model_json_schema()`` 后的 dict 给 ``schema`` 字段即可触发
    服务端结构化输出（部分实现如 vllm 也会校验 schema 合法）。
    """

    # 允许同时用 Python 字段名（``schema_``）和 alias（``schema``）构造：
    # - Python 端用 ``schema_=...`` 避开 builtin ``schema`` 命名冲突；
    # - 协议序列化时 ``by_alias=True`` 输出 ``schema`` 键（OpenAI-compatible 需要）。
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str = Field(
        ...,
        description=(
            "固定为 'json_schema'；'json_object' 在 OpenAI 兼容协议中已被 json_schema 取代。"
        ),
    )
    schema_: dict[str, Any] = Field(
        ...,
        alias="schema",
        description=(
            "Pydantic ``model_json_schema()`` 输出；含 properties / required / type='object'。"
        ),
    )

    # 不重写 model_dump：让 Pydantic 默认行为生效。
    # 调用方传 ``by_alias=True`` 时输出 ``schema``（OpenAI-compatible 协议需要），
    # 不传时输出 ``schema_``（Python 字段名，便于日志 / 调试）。


class ChatRequest(BaseModel):
    """ModelGateway 的入站请求（OpenAI-compatible 协议子集）。"""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(
        ...,
        description="目标模型名；取值自 Config.model_name，默认 'med-policy-parser'。",
    )
    messages: list[ChatMessage] = Field(
        ...,
        min_length=1,
        description="按时间序的消息列表；至少 1 条 system 或 user 消息。",
    )
    temperature: float = Field(
        default=0.0,
        ge=0.0,
        le=2.0,
        description="采样温度；本项目固定 0 以保结构化输出稳定。",
    )
    response_format: ChatResponseFormat | None = Field(
        default=None,
        description=(
            "结构化输出约束；由 gateway 在调 chat() 时根据 response_schema 自动填入。"
        ),
    )
    request_id: str | None = Field(
        default=None,
        description="可选请求 ID；用于审计与日志聚合。无值时 gateway 自动生成 uuid。",
    )


class ChatUsage(BaseModel):
    """模型调用 token 计数（OpenAI-compatible ``usage`` 字段）。"""

    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int = Field(..., ge=0, description="输入 token 数；审计与计费依赖。")
    completion_tokens: int = Field(..., ge=0, description="输出 token 数；审计与计费依赖。")
    total_tokens: int = Field(..., ge=0, description="总 token 数；与 prompt + completion 自洽。")


class ChatResponse(BaseModel):
    """ModelGateway 的出站响应（OpenAI-compatible 协议子集）。

    gateway 解析后会再用 ``response_schema`` 强校验 ``content`` 字段；
    校验失败抛 ``ModelSchemaMismatchError``，业务层拿不到这个对象。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., description="上游响应 ID；用于日志去重。")
    model: str = Field(..., description="上游实际使用的模型名；与请求可能不同。")
    content: str = Field(..., description="模型返回文本；JSON schema 模式下应为合法 JSON 串。")
    finish_reason: str = Field(
        default="stop",
        description=(
            "停止原因；'stop' / 'length' / 'content_filter' / 'tool_calls'。"
            "结构化模式下应为 'stop'。"
        ),
    )
    usage: ChatUsage | None = Field(
        default=None,
        description="Token 计数；部分上游实现可能为 null，gateway 会用 0 兜底。",
    )


# ---------------------------------------------------------------------------
# 调用元数据（gateway 内部回传给业务层）
# ---------------------------------------------------------------------------


class CallMetadata(BaseModel):
    """ModelGateway 单次调用的可审计元数据。

    业务层调用 ``gateway.chat(messages, response_schema)`` 后拿到
    ``(parsed_obj, CallMetadata)``；CallMetadata 会被
    ``AuditLogger.log_model_call`` 写入 ``model_calls[]``。
    """

    model_config = ConfigDict(extra="forbid")

    model_id: str = Field(
        ...,
        description="实际调用模型名（与请求可能不同，上游可重写）。",
    )
    prompt_tokens: int = Field(default=0, ge=0, description="输入 token 数；缺省 0 兜底。")
    completion_tokens: int = Field(default=0, ge=0, description="输出 token 数；缺省 0 兜底。")
    latency_ms: int = Field(
        ...,
        ge=0,
        description="端到端耗时（毫秒）；含网络 / 上游推理 / 校验。",
    )
    result_schema_ok: bool = Field(
        ...,
        description=(
            "结构化校验是否通过；False 表示上游返回的 JSON 不匹配 response_schema，"
            "gateway 已抛 ModelSchemaMismatchError。CallMetadata 本身仍可被审计层记录"
            "（用于事后定位模型偏离 schema 的频次）。"
        ),
    )
    error_code: str | None = Field(
        default=None,
        description=(
            "失败时的错误码（如 MODEL_UNREACHABLE / MODEL_SCHEMA_MISMATCH）；"
            "成功时为 None。"
        ),
    )


# ---------------------------------------------------------------------------
# 条款抽取（业务层专用）
# ---------------------------------------------------------------------------


class ClauseExtractionRequest(BaseModel):
    """条款抽取请求（业务层 → ModelGateway）。

    gateway 内部会再包成 ``ChatRequest`` 并把 ``page_layout`` 摘要
    拼到 user message；本类只描述业务输入。
    """

    model_config = ConfigDict(extra="forbid")

    template_id: str = Field(
        ...,
        description=(
            "模板 ID；与 templates_engine.TEMPLATE_REGISTRY 的键一致，"
            "取值 'settlement_field' / 'catalog_adjustment' / 'violation_negative'。"
        ),
    )
    template_version: str = Field(
        ...,
        description="模板版本号；如 '2025-v1'。gateway 在 prompt 中显式告知模型当前版本。",
    )
    page_layout_summary: str = Field(
        ...,
        description=(
            "page_layout 的文本摘要（main_pages / attachment_pages / table_regions 概要）；"
            "gateway 不会把整份 page_layout 喂给模型，缩减 token。"
        ),
    )
    pdf_sha256: str = Field(
        ...,
        min_length=64,
        max_length=64,
        description="PDF 字节 SHA-256 十六进制；64 字符；用于审计与回放。",
    )


class ClauseExtractionResponse(BaseModel):
    """条款抽取响应（单条 clause）。

    与 ``templates_engine.base.BASE_TEMPLATE_FIELDS`` 对齐：
    clause_no / effective_date / scope / target_codes / grouper_version / his_target_table。
    加了 ``clause_text`` 存原文摘录（与字段名同义但更直接）。
    """

    model_config = ConfigDict(extra="forbid")

    clause_no: str = Field(
        ...,
        min_length=1,
        description=(
            "条款编号；与模板语义一致："
            "settlement_field='settlement_field_<partition>_p<page>_<idx>'、"
            "catalog_adjustment='catalog_adjustment_p<page>_<idx>'、"
            "violation_negative='第(38|40)条\\d?'。"
        ),
    )
    clause_text: str = Field(
        ...,
        min_length=1,
        description="条款原文摘录（不再二次翻译，便于审计回看 PDF 上下文）。",
    )
    effective_date: str = Field(
        ...,
        description=(
            "生效日期；'YYYY-MM-DD' 格式。模板层 _enforce_template_rules 会再次校验格式。"
        ),
    )
    scope: str = Field(
        ...,
        min_length=1,
        description=(
            "适用范围；如 settlement_field 的 4 个分区名 / violation_negative 的 '一般违规'|'骗保'。"
        ),
    )
    target_codes: list[str] = Field(
        default_factory=list,
        description=(
            "绑定编码列表；DRG* / DIP* / CAT_CODE_* / FIELD_* 等。允许 [] "
            "（violation_negative 的违规条款不一定绑定编码），但不允许 None。"
        ),
    )
    grouper_version: str = Field(
        ...,
        description=(
            "分组器版本；如 '2025-v1'。mapping.grouper_resolver 按 target_codes 前缀定位分组器。"
        ),
    )
    his_target_table: str = Field(
        ...,
        description=(
            "HIS 写库目标表；必须命中 his_writer.whitelist.WHITELIST_TABLES 三张表之一："
            "'his_policy_rule' / 'his_grouper_version' / 'his_settlement_field'。"
        ),
    )
