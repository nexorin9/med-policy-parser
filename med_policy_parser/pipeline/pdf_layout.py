"""PDF 版面拆解（主干第一段可执行）。

源产品能力参考：
    - ``github_ref/docling/pipeline/base_pipeline.py`` —— ``BasePipeline`` /
      ``LayoutPipelineStage`` 多阶段编排思路：把「输入 → 多阶段 → 输出」写成
      可观察的阶段序列，每阶段产出可核对中间态。本模块只取其编排骨架：
      「单次开 PDF → 单页逐一扫描 → 文本密度分流 → 表格定位」，不引入 VLM /
      ASR / OCR 子流程（与医保 PDF 业务不符）。

设计要点：
    1. **入站格式**：``pdf_bytes: bytes``，由 web / 模板路由 / CLI 传进来。
    2. **版式分类**：以每页非空白字符数（``chars`` 过滤 ``\s``）作为密度判
       据；低密度页（< ``LOW_DENSITY_CHARS``）归 ``attachment_pages``，其余
       归 ``main_pages``。这样附页（极少文字、几乎纯图示）不会污染正文抽取。
    3. **表格区域**：用 ``pdfplumber.Page.find_tables()`` 取每张表的
       ``(x0, top, x1, bottom)`` 框，归一为 ``[x0, y0, x1, y1]`` JSON 形式
       留给模板层使用。
    4. **失败语义**：超 50 MB 抛 ``PdfTooLargeError``；所有页均无文字层
       （扫描件 / 图像导出）抛 ``PdfNoTextLayerError``；部分页无文字不
       视为扫描件，按低密度页归入 ``attachment_pages``。
    5. **可核对性**：返回值不含任何患者可识别字段；``pdf_sha256`` 与入站
       字节唯一绑定，便于上游做幂等键（见 ``idempotency`` 模块）。
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from typing import Any

import pdfplumber

from ..errors import PdfNoTextLayerError, PdfTooLargeError


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 与 Config.upload_max_bytes 默认值保持一致；可被 layout_pdf() 调用方覆盖
MAX_PDF_BYTES: int = 50 * 1024 * 1024

# 文本密度阈值（每页非空白字符数）。低于此值视作附页 / 附件 / 空白页。
LOW_DENSITY_CHARS: int = 50


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TableRegion:
    """PDF 单张表格区域。

    ``bbox`` 单位是 PDF 坐标系（左下原点；与 pdfplumber.Page.chars 一致）。
    """

    page: int
    bbox: tuple[float, float, float, float]
    n_rows: int
    n_cols: int


@dataclass(frozen=True)
class PageLayout:
    """单 PDF 的版式结果。"""

    main_pages: list[int] = field(default_factory=list)
    attachment_pages: list[int] = field(default_factory=list)
    table_regions: list[TableRegion] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "main_pages": list(self.main_pages),
            "attachment_pages": list(self.attachment_pages),
            "table_regions": [
                {
                    "page": t.page,
                    "bbox": [t.bbox[0], t.bbox[1], t.bbox[2], t.bbox[3]],
                    "n_rows": t.n_rows,
                    "n_cols": t.n_cols,
                }
                for t in self.table_regions
            ],
        }


@dataclass(frozen=True)
class LayoutResult:
    """``layout_pdf`` 返回值（含摘要与入站哈希）。"""

    pdf_sha256: str
    page_layout: PageLayout
    total_pages: int
    main_count: int
    attachment_count: int
    table_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pdf_sha256": self.pdf_sha256,
            "page_layout": self.page_layout.to_dict(),
            "summary": {
                "total_pages": self.total_pages,
                "main_count": self.main_count,
                "attachment_count": self.attachment_count,
                "table_count": self.table_count,
            },
        }


# ---------------------------------------------------------------------------
# 主函数
# ---------------------------------------------------------------------------


def page_text_density(page: pdfplumber.page.Page) -> int:
    """返回单页非空白字符数（用于密度分类）。

    pdfplumber 默认 ``extract_text()`` 会把字符拼成字符串，剔除空白后即可
    作为密度代理。空字符串 / ``None`` 一律返回 0。
    """

    text = page.extract_text() or ""
    return sum(1 for c in text if not c.isspace())


def _classify_page(chars: int) -> str:
    """根据字符数返回 ``"main"`` 或 ``"attachment"``。"""

    if chars < LOW_DENSITY_CHARS:
        return "attachment"
    return "main"


def _detect_tables(page: pdfplumber.page.Page) -> list[TableRegion]:
    """调用 ``pdfplumber.Page.find_tables()`` 并归一化。"""

    regions: list[TableRegion] = []
    for tbl in page.find_tables():
        # pdfplumber 给出 (x0, top, x1, bottom)；rows / cells 在 bbox 内
        try:
            rows = len(tbl.extract())
        except Exception:
            rows = 0
        n_cols = 0
        for row in rows and tbl.extract() or []:
            n_cols = max(n_cols, len(row))
        regions.append(
            TableRegion(
                page=0,  # 由调用方回填
                bbox=(float(tbl.bbox[0]), float(tbl.bbox[1]), float(tbl.bbox[2]), float(tbl.bbox[3])),
                n_rows=rows,
                n_cols=n_cols,
            )
        )
    return regions


def layout_pdf(
    pdf_bytes: bytes,
    *,
    max_bytes: int = MAX_PDF_BYTES,
) -> dict[str, Any]:
    """PDF 版面拆解主入口。

    :param pdf_bytes: 入站 PDF 字节（通常来自 web ``UploadFile.read()``）。
    :param max_bytes: 大小上限；超过抛 ``PdfTooLargeError``。
    :return: 可 JSON 序列化的 ``LayoutResult.to_dict()``。
    :raises PdfTooLargeError: 入站超过 ``max_bytes``。
    :raises PdfNoTextLayerError: 所有页均无文字层（扫描件 / 图像导出）。
    """

    if pdf_bytes is None:
        raise PdfTooLargeError(
            "pdf_bytes is None",
            context={"size_bytes": 0, "max_bytes": max_bytes},
        )
    size = len(pdf_bytes)
    if size > max_bytes:
        raise PdfTooLargeError(
            f"PDF size {size} bytes exceeds limit {max_bytes} bytes",
            context={"size_bytes": size, "max_bytes": max_bytes},
        )

    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    main_pages: list[int] = []
    attachment_pages: list[int] = []
    table_regions: list[TableRegion] = []

    any_text = False

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for idx, page in enumerate(pdf.pages, start=1):
                chars = page_text_density(page)
                if chars > 0:
                    any_text = True
                kind = _classify_page(chars)
                if kind == "main":
                    main_pages.append(idx)
                else:
                    attachment_pages.append(idx)
                for region in _detect_tables(page):
                    table_regions.append(
                        TableRegion(
                            page=idx,
                            bbox=region.bbox,
                            n_rows=region.n_rows,
                            n_cols=region.n_cols,
                        )
                    )
    except PdfTooLargeError:
        raise
    except PdfNoTextLayerError:
        raise
    except Exception as e:  # noqa: BLE001
        # pdfplumber 自身会抛 PdfminerException 等；统一翻译为 PDF_NO_TEXT_LAYER
        # 之外的业务错误不归本模块管，向上抛
        raise PdfNoTextLayerError(
            f"failed to open or parse PDF: {e}",
            context={"reason": str(e)},
        ) from e

    if not any_text:
        # 整份 PDF 均无可识别文字 → 扫描件 / 图像导出
        raise PdfNoTextLayerError(
            "PDF has no extractable text layer on any page",
            context={"total_pages": len(main_pages) + len(attachment_pages)},
        )

    layout = PageLayout(
        main_pages=main_pages,
        attachment_pages=attachment_pages,
        table_regions=table_regions,
    )
    result = LayoutResult(
        pdf_sha256=pdf_sha256,
        page_layout=layout,
        total_pages=len(main_pages) + len(attachment_pages),
        main_count=len(main_pages),
        attachment_count=len(attachment_pages),
        table_count=len(table_regions),
    )
    return result.to_dict()
