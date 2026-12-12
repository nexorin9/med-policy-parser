"""errors.py 单元测试。"""

from __future__ import annotations

from med_policy_parser import (
    AppError,
    ERROR_HTTP_MAP,
    FieldContractViolationError,
    PdfNoTextLayerError,
    PdfTooLargeError,
    http_status_for,
)


def test_app_error_carries_code_and_context() -> None:
    err = PdfTooLargeError(">50MB", context={"size_bytes": 60 * 1024 * 1024})
    assert err.code == "PDF_TOO_LARGE"
    assert err.message == ">50MB"
    assert err.context == {"size_bytes": 60 * 1024 * 1024}
    assert isinstance(err, AppError)
    assert str(err) == ">50MB"


def test_pdf_no_text_layer_code() -> None:
    err = PdfNoTextLayerError("scanned", context={"page": 1})
    assert err.code == "PDF_NO_TEXT_LAYER"
    assert err.context == {"page": 1}


def test_http_map_exposes_known_codes() -> None:
    assert ERROR_HTTP_MAP["FILE_NOT_FOUND"] == 404
    assert ERROR_HTTP_MAP["WHITELIST_VIOLATION"] == 403
    assert ERROR_HTTP_MAP["CONFIRM_REQUIRED"] == 409
    assert ERROR_HTTP_MAP["PDF_TOO_LARGE"] == 413
    assert ERROR_HTTP_MAP["MODEL_UNREACHABLE"] == 502


def test_http_status_for_unknown_defaults_500() -> None:
    assert http_status_for("SOMETHING_NEW") == 500
    assert http_status_for("PDF_NO_TEXT_LAYER") == 422


def test_to_dict_includes_all_fields() -> None:
    err = FieldContractViolationError("missing clause_no", context={"field": "clause_no"})
    d = err.to_dict()
    assert d["code"] == "FIELD_CONTRACT_VIOLATION"
    assert d["message"] == "missing clause_no"
    assert d["context"] == {"field": "clause_no"}
