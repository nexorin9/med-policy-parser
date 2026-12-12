"""``med_policy_parser.model_gateway.schemas`` 的契约测试。

覆盖 4 类强制行为：

a. 合法字段构造 ChatRequest / ChatResponse / ClauseExtractionRequest /
   ClauseExtractionResponse / CallMetadata 全部成功（BaseModel 实例可生成）。
b. 缺 ``clause_no`` 必填字段抛 ``pydantic.ValidationError``（不静默通过）。
c. 多余字段被 ``extra='forbid'`` 拒掉（gateway 拿到上游多吐字段即抛错）。
d. ``ClauseExtractionResponse.model_json_schema()`` 含 ``clause_no`` 字段
   且 required 列表包含该字段——证明 schema 可直接喂给 OpenAI-compatible
   ``response_format={'type': 'json_schema', 'schema': ...}``。

不依赖任何 HIS / Model 真实端点；纯本地 Pydantic 校验。
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from med_policy_parser.model_gateway.schemas import (
    CallMetadata,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatResponseFormat,
    ChatUsage,
    ClauseExtractionRequest,
    ClauseExtractionResponse,
)


# ---------------------------------------------------------------------------
# (a) 合法字段构造
# ---------------------------------------------------------------------------


def test_a_chat_request_constructs_ok() -> None:
    req = ChatRequest(
        model="med-policy-parser",
        messages=[
            ChatMessage(role="system", content="你是医保政策抽取助手。"),
            ChatMessage(role="user", content="请抽取 page 1 表格。"),
        ],
        temperature=0.0,
    )
    assert req.model == "med-policy-parser"
    assert len(req.messages) == 2
    assert req.messages[0].role == "system"
    assert req.temperature == 0.0
    assert req.response_format is None
    assert req.request_id is None


def test_a_chat_response_constructs_ok() -> None:
    resp = ChatResponse(
        id="cmpl-001",
        model="med-policy-parser",
        content='{"clause_no": "settlement_field_basic_info_p1_1"}',
        finish_reason="stop",
        usage=ChatUsage(prompt_tokens=120, completion_tokens=18, total_tokens=138),
    )
    assert resp.id == "cmpl-001"
    assert resp.usage is not None
    assert resp.usage.total_tokens == 138


def test_a_call_metadata_constructs_ok() -> None:
    md = CallMetadata(
        model_id="med-policy-parser",
        prompt_tokens=120,
        completion_tokens=18,
        latency_ms=820,
        result_schema_ok=True,
    )
    assert md.result_schema_ok is True
    assert md.error_code is None


def test_a_clause_extraction_request_constructs_ok() -> None:
    # 64 hex chars
    pdf_sha = "a" * 64
    req = ClauseExtractionRequest(
        template_id="settlement_field",
        template_version="2025-v1",
        page_layout_summary="main=4, attachment=2, table_regions=[p3:字段表]",
        pdf_sha256=pdf_sha,
    )
    assert req.template_id == "settlement_field"
    assert req.pdf_sha256 == pdf_sha


def test_a_clause_extraction_response_constructs_ok() -> None:
    resp = ClauseExtractionResponse(
        clause_no="settlement_field_basic_info_p1_1",
        clause_text="字段名: 数据起始时间",
        effective_date="2025-01-01",
        scope="基本信息区",
        target_codes=["FIELD_DATA_START_DATE"],
        grouper_version="2025-v1",
        his_target_table="his_settlement_field",
    )
    assert resp.his_target_table == "his_settlement_field"
    assert resp.target_codes == ["FIELD_DATA_START_DATE"]


# ---------------------------------------------------------------------------
# (b) 缺 clause_no 抛 ValidationError
# ---------------------------------------------------------------------------


def test_b_missing_clause_no_raises() -> None:
    """``clause_no`` 是必填；缺它必须 ValidationError，不允许默认 None。"""
    with pytest.raises(ValidationError) as exc_info:
        ClauseExtractionResponse(
            # clause_no 故意缺失
            clause_text="字段名: 数据起始时间",
            effective_date="2025-01-01",
            scope="基本信息区",
            target_codes=[],
            grouper_version="2025-v1",
            his_target_table="his_settlement_field",
        )
    # 错误里应该出现 clause_no 字样
    assert "clause_no" in str(exc_info.value)


def test_b_blank_clause_no_raises() -> None:
    """``min_length=1`` 也不允许空串。"""
    with pytest.raises(ValidationError) as exc_info:
        ClauseExtractionResponse(
            clause_no="",
            clause_text="x",
            effective_date="2025-01-01",
            scope="基本信息区",
            target_codes=[],
            grouper_version="2025-v1",
            his_target_table="his_settlement_field",
        )
    assert "clause_no" in str(exc_info.value)


def test_b_invalid_pdf_sha256_length_raises() -> None:
    """``pdf_sha256`` 必须是 64 字符 hex。短 1 字符必报。"""
    with pytest.raises(ValidationError) as exc_info:
        ClauseExtractionRequest(
            template_id="settlement_field",
            template_version="2025-v1",
            page_layout_summary="main=4",
            pdf_sha256="a" * 63,  # 短 1 字符
        )
    assert "pdf_sha256" in str(exc_info.value)


# ---------------------------------------------------------------------------
# (c) 多余字段被 extra='forbid' 拒掉
# ---------------------------------------------------------------------------


def test_c_extra_field_on_clause_response_rejected() -> None:
    """上游多吐 ``forbidden_field`` 必须抛 ValidationError。"""
    with pytest.raises(ValidationError) as exc_info:
        ClauseExtractionResponse(
            clause_no="settlement_field_basic_info_p1_1",
            clause_text="字段名: 数据起始时间",
            effective_date="2025-01-01",
            scope="基本信息区",
            target_codes=[],
            grouper_version="2025-v1",
            his_target_table="his_settlement_field",
            forbidden_field="不该出现",  # type: ignore[call-arg]
        )
    # forbid 模式报错信息含 'Extra inputs' 字样
    msg = str(exc_info.value)
    assert "forbidden_field" in msg or "Extra inputs" in msg


def test_c_extra_field_on_chat_request_rejected() -> None:
    """ChatRequest 不接受未声明字段。"""
    with pytest.raises(ValidationError) as exc_info:
        ChatRequest(
            model="med-policy-parser",
            messages=[ChatMessage(role="user", content="hi")],
            top_p=0.9,  # type: ignore[call-arg]  # 未声明字段
        )
    msg = str(exc_info.value)
    assert "top_p" in msg or "Extra inputs" in msg


def test_c_extra_field_on_chat_response_rejected() -> None:
    """ChatResponse 不接受未声明字段（如上游多吐 ``system_fingerprint``）。"""
    with pytest.raises(ValidationError) as exc_info:
        ChatResponse(
            id="cmpl-001",
            model="med-policy-parser",
            content="{}",
            system_fingerprint="fp_x",  # type: ignore[call-arg]
        )
    msg = str(exc_info.value)
    assert "system_fingerprint" in msg or "Extra inputs" in msg


# ---------------------------------------------------------------------------
# (d) model_json_schema() 含 clause_no 且 required
# ---------------------------------------------------------------------------


def test_d_clause_response_json_schema_contains_clause_no() -> None:
    schema = ClauseExtractionResponse.model_json_schema()
    props = schema.get("properties", {})
    assert "clause_no" in props, (
        "ClauseExtractionResponse.model_json_schema() 必须含 clause_no 字段，"
        f"实际 properties={list(props.keys())}"
    )
    # 字段也必须在 required 列表
    assert "clause_no" in schema.get("required", []), (
        "clause_no 是必填；schema 的 required 必须包含它，否则上游可能不传。"
    )
    # his_target_table 同样必填
    assert "his_target_table" in schema.get("required", [])
    # target_codes 允许空列表但不允许 None
    tc = props.get("target_codes", {})
    assert tc.get("type") == "array"
    assert tc.get("items", {}).get("type") == "string"


def test_d_chat_request_json_schema_round_trip() -> None:
    """schema 必须可序列化为 JSON（喂给 response_format 前的最后一步）。"""
    schema = ChatRequest.model_json_schema()
    blob = json.dumps(schema, ensure_ascii=False)
    parsed = json.loads(blob)
    assert parsed["type"] == "object"
    assert "model" in parsed["properties"]
    assert "messages" in parsed["properties"]
    assert "model" in parsed["required"]
    assert "messages" in parsed["required"]


def test_d_chat_response_format_alias_round_trip() -> None:
    """ChatResponseFormat 用 alias 'schema'；model_dump(by_alias=True) 应输出 ``schema`` 键。"""
    rf = ChatResponseFormat(
        type="json_schema",
        schema={"type": "object", "properties": {"x": {"type": "string"}}},
    )
    dumped = rf.model_dump(by_alias=True)
    assert "schema" in dumped
    assert dumped["schema"]["type"] == "object"
    # 不带 by_alias 时字段名应是 schema_
    dumped_default = rf.model_dump()
    assert "schema_" in dumped_default
