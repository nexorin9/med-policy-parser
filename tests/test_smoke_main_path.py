"""主路径冒烟测试：errors / config 最小可执行。"""

from __future__ import annotations

import pytest

from med_policy_parser import Config, ConfigMissingError, PdfNoTextLayerError


def test_pdf_no_text_layer_can_be_raised_and_caught() -> None:
    with pytest.raises(PdfNoTextLayerError) as exc:
        raise PdfNoTextLayerError("scanned PDF", context={"page": 3})
    assert exc.value.code == "PDF_NO_TEXT_LAYER"
    assert exc.value.context == {"page": 3}


def test_config_from_env_raises_with_field_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_BASE_URL", "http://x")
    monkeypatch.setenv("MODEL_API_KEY", "k")
    monkeypatch.delenv("HIS_DB_URL", raising=False)
    with pytest.raises(ConfigMissingError) as exc:
        Config.from_env()
    assert exc.value.context.get("env_var") == "HIS_DB_URL"
