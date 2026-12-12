"""``pipeline.pdf_layout`` 版面拆解单元测试。

四个测试场景：

  a) 5 页样例（3 正文 + 2 附页）→ main_pages == [1,2,3]，attachment_pages == [4,5]
  b) 扫描件样例（无文字层）→ 抛 ``PdfNoTextLayerError``
  c) 表格样例 → ``len(table_regions) >= 1``
  d) 60MB 假字节 → 抛 ``PdfTooLargeError``

所有样例 PDF 由 ``tests/fixtures/build_sample_pdfs.py`` 一次性构建。
"""

from __future__ import annotations

import os

import pytest

from med_policy_parser import (
    PdfNoTextLayerError,
    PdfTooLargeError,
)
from med_policy_parser.pipeline import MAX_PDF_BYTES, layout_pdf


HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
EXAMPLES = os.path.join(HERE, "..", "data", "examples")
EXAMPLES = os.path.abspath(EXAMPLES)


# ---------------------------------------------------------------------------
# 必要 sample PDF
# ---------------------------------------------------------------------------


def _ensure_samples() -> None:
    """测试启动时按需重建 4 类样例 PDF。"""

    # 全部存在则跳过（CI 默认会先跑 build_sample_pdfs.py）
    needed = [
        "three_main_pages.pdf",
        "five_with_two_attachments.pdf",
        "scanned_image.pdf",
        "single_table.pdf",
    ]
    if all(os.path.exists(os.path.join(EXAMPLES, n)) for n in needed):
        return
    # 缺样例 → 调用 fixture builder 重建
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_sample_pdfs", os.path.join(FIXTURES, "build_sample_pdfs.py")
    )
    assert spec and spec.loader, "cannot load build_sample_pdfs module"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.build_all(FIXTURES)


@pytest.fixture(scope="module", autouse=True)
def _bootstrap() -> None:
    _ensure_samples()


# ---------------------------------------------------------------------------
# a) 5 页样例：主/附页分类
# ---------------------------------------------------------------------------


def test_five_pages_classifies_main_and_attachments() -> None:
    pdf_path = os.path.join(EXAMPLES, "five_with_two_attachments.pdf")
    with open(pdf_path, "rb") as fh:
        data = layout_pdf(fh.read())

    assert "pdf_sha256" in data
    assert isinstance(data["pdf_sha256"], str) and len(data["pdf_sha256"]) == 64

    page_layout = data["page_layout"]
    assert page_layout["main_pages"] == [1, 2, 3]
    assert page_layout["attachment_pages"] == [4, 5]

    summary = data["summary"]
    assert summary["total_pages"] == 5
    assert summary["main_count"] == 3
    assert summary["attachment_count"] == 2
    # 第 2 页有附表 → 至少 1 个表格区域
    assert summary["table_count"] >= 1
    assert len(page_layout["table_regions"]) >= 1


# ---------------------------------------------------------------------------
# b) 扫描件样例：抛 PDF_NO_TEXT_LAYER
# ---------------------------------------------------------------------------


def test_scanned_image_raises_pdf_no_text_layer() -> None:
    pdf_path = os.path.join(EXAMPLES, "scanned_image.pdf")
    with open(pdf_path, "rb") as fh:
        pdf_bytes = fh.read()

    with pytest.raises(PdfNoTextLayerError) as excinfo:
        layout_pdf(pdf_bytes)

    err = excinfo.value
    assert err.code == "PDF_NO_TEXT_LAYER"
    assert "total_pages" in err.context


# ---------------------------------------------------------------------------
# c) 表格样例：至少 1 张表格区域
# ---------------------------------------------------------------------------


def test_single_table_detects_at_least_one_table_region() -> None:
    pdf_path = os.path.join(EXAMPLES, "single_table.pdf")
    with open(pdf_path, "rb") as fh:
        data = layout_pdf(fh.read())

    page_layout = data["page_layout"]
    assert len(page_layout["table_regions"]) >= 1

    # 单表 → 至少 4 行 4 列（1 header + 3 data rows × 4 cols）
    region = page_layout["table_regions"][0]
    assert region["page"] == 1
    assert region["n_rows"] >= 2
    assert region["n_cols"] >= 2
    bbox = region["bbox"]
    assert len(bbox) == 4
    assert bbox[0] < bbox[2]
    assert bbox[1] < bbox[3]

    # 主路径只 1 页，附页 0
    assert page_layout["main_pages"] == [1]
    assert page_layout["attachment_pages"] == []


# ---------------------------------------------------------------------------
# d) 60 MB 假字节：抛 PDF_TOO_LARGE
# ---------------------------------------------------------------------------


def test_huge_pdf_raises_too_large() -> None:
    # 60 MB 假 PDF 字节
    header = b"%PDF-1.4\n"
    huge = header + b"X" * (60 * 1024 * 1024)
    assert len(huge) > MAX_PDF_BYTES

    with pytest.raises(PdfTooLargeError) as excinfo:
        layout_pdf(huge)

    err = excinfo.value
    assert err.code == "PDF_TOO_LARGE"
    assert err.context["size_bytes"] == len(huge)
    assert err.context["max_bytes"] == MAX_PDF_BYTES


# ---------------------------------------------------------------------------
# e) 辅助：三页正文样例 → 全部归 main
# ---------------------------------------------------------------------------


def test_three_main_pages_all_classified_as_main() -> None:
    pdf_path = os.path.join(EXAMPLES, "three_main_pages.pdf")
    with open(pdf_path, "rb") as fh:
        data = layout_pdf(fh.read())

    page_layout = data["page_layout"]
    assert page_layout["main_pages"] == [1, 2, 3]
    assert page_layout["attachment_pages"] == []
    assert data["summary"]["total_pages"] == 3
    assert data["summary"]["main_count"] == 3
    assert data["summary"]["attachment_count"] == 0
