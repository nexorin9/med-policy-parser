"""构造 T4 测试用的脱敏样例 PDF。

本脚本生成 5 类样例（均为**占位文本**，禁止写入任何患者可识别字段
——住院号 / 就诊号 / 身份证号 / 医保号 / 患者化名）：

  1. ``three_main_pages.pdf``  —— 3 页正文
  2. ``five_with_two_attachments.pdf``  —— 5 页（3 正文 + 2 附页）
  3. ``scanned_image.pdf``  —— 1 页纯位图（无文字层，触发 PDF_NO_TEXT_LAYER）
  4. ``single_table.pdf``  —— 1 页正文 + 1 张表格
  5. ``huge_fake.pdf``  —— 60 MB 假 PDF 字节（用于触发 PDF_TOO_LARGE）

直接运行：
    python tests/fixtures/build_sample_pdfs.py
"""

from __future__ import annotations

import os

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# 占位正文（脱敏；不出现任何 PII 关键词）
# ---------------------------------------------------------------------------

_PLACEHOLDER_LINES = [
    "第一条  本通知适用于本统筹地区医保定点医疗机构。",
    "第二条  结算清单字段按本省医保局 <EXAMPLE_VERSION> 版本执行。",
    "第三条  涉及 DRG 入组的，按 <EXAMPLE_DRG> 校验；DIP 入组的，按 <EXAMPLE_DIP> 校验。",
    "第四条  政策生效日期为 <EXAMPLE_DATE>。",
    "第五条  各定点机构应在生效前完成字段映射与对照测试。",
    "第六条  任何口径调整需经主管复核与备案。",
    "第七条  本通知由本统筹地区医保办负责解释。",
    "附则：未尽事宜按现行医保法律法规与本省实施细则执行。",
]


# ---------------------------------------------------------------------------
# 1) three_main_pages.pdf  —— 3 页正文
# ---------------------------------------------------------------------------


def build_three_main_pages(out_path: str) -> str:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    doc = SimpleDocTemplate(out_path, pagesize=A4, topMargin=2 * cm, bottomMargin=2 * cm)
    styles = getSampleStyleSheet()

    story = []
    for page_no in range(1, 4):
        if page_no > 1:
            story.append(PageBreak())
        story.append(Paragraph(f"医保办政策文件样例（脱敏） — 第 {page_no} 页", styles["Title"]))
        story.append(Spacer(1, 0.6 * cm))
        for line in _PLACEHOLDER_LINES:
            story.append(Paragraph(line, styles["Normal"]))
            story.append(Spacer(1, 0.3 * cm))

    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# 2) five_with_two_attachments.pdf  —— 5 页（3 正文 + 2 附页）
# ---------------------------------------------------------------------------


def build_five_with_two_attachments(out_path: str) -> str:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    doc = SimpleDocTemplate(out_path, pagesize=A4, topMargin=2 * cm, bottomMargin=2 * cm)
    styles = getSampleStyleSheet()

    story = []

    # 第 1 页：标题 + 正文
    story.append(Paragraph("医保办政策文件样例（脱敏）", styles["Title"]))
    story.append(Spacer(1, 0.6 * cm))
    for line in _PLACEHOLDER_LINES:
        story.append(Paragraph(line, styles["Normal"]))
        story.append(Spacer(1, 0.3 * cm))
    story.append(PageBreak())

    # 第 2 页：表格 + 续正文
    story.append(Paragraph("附表  结算清单字段分区（脱敏）", styles["Heading2"]))
    story.append(Spacer(1, 0.4 * cm))
    data = [
        ["字段名", "类型", "口径"],
        ["<EXAMPLE_FIELD_A>", "string", "基本信息"],
        ["<EXAMPLE_FIELD_B>", "number", "住院诊疗"],
        ["<EXAMPLE_FIELD_C>", "code", "医疗收费"],
    ]
    tbl = Table(data, colWidths=[5 * cm, 3 * cm, 4 * cm])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 0.5 * cm))
    story.append(Paragraph("说明：以上字段为占位符，不含真实业务数据。", styles["Italic"]))
    story.append(PageBreak())

    # 第 3 页：续正文
    story.append(Paragraph("补充说明", styles["Heading2"]))
    story.append(Spacer(1, 0.4 * cm))
    for line in _PLACEHOLDER_LINES:
        story.append(Paragraph(line, styles["Normal"]))
        story.append(Spacer(1, 0.3 * cm))
    story.append(PageBreak())

    # 第 4 页：附页（极少量文字）
    story.append(Paragraph("附页", styles["Heading2"]))
    story.append(Spacer(1, 1 * cm))
    story.append(Paragraph("（封面 / 附页，无正文）", styles["Normal"]))
    story.append(PageBreak())

    # 第 5 页：附页（极少量文字）
    story.append(Paragraph("附件", styles["Heading2"]))
    story.append(Spacer(1, 1 * cm))
    story.append(Paragraph("（附件，无正文）", styles["Normal"]))

    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# 3) scanned_image.pdf  —— 1 页纯位图（无文字层）
# ---------------------------------------------------------------------------


def build_scanned_image(out_path: str) -> str:
    """直接用 canvas 在指定位置画一张占位图（无文字层）。

    pdfplumber 对没有 ``BT...ET`` 文字块的纯绘图页视为无文字层。
    """
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    c = canvas.Canvas(out_path, pagesize=A4)
    width, height = A4
    # 画一个矩形 + 斜线作为「扫描件图像」占位（不写任何 text object）
    c.setStrokeColor(colors.grey)
    c.setFillColor(colors.lightgrey)
    c.rect(2 * cm, 4 * cm, width - 4 * cm, height - 8 * cm, stroke=1, fill=1)
    c.setFillColor(colors.black)
    c.line(3 * cm, 5 * cm, width - 3 * cm, height - 5 * cm)
    c.line(3 * cm, height - 5 * cm, width - 3 * cm, 5 * cm)
    # 关键：完全不调用 drawString / drawText —— 整页无文字对象
    c.showPage()
    c.save()
    return out_path


# ---------------------------------------------------------------------------
# 4) single_table.pdf  —— 1 页正文 + 1 张表格
# ---------------------------------------------------------------------------


def build_single_table(out_path: str) -> str:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    doc = SimpleDocTemplate(out_path, pagesize=A4, topMargin=2 * cm, bottomMargin=2 * cm)
    styles = getSampleStyleSheet()

    story = []
    story.append(Paragraph("医保办政策文件样例（脱敏）", styles["Title"]))
    story.append(Spacer(1, 0.6 * cm))
    story.append(Paragraph("本表用于测试版式拆解与表格区域识别。", styles["Normal"]))
    story.append(Spacer(1, 0.4 * cm))
    data = [
        ["字段名", "类型", "口径", "备注"],
        ["<EXAMPLE_FIELD_A>", "string", "基本信息", "<EXAMPLE_NOTE>"],
        ["<EXAMPLE_FIELD_B>", "number", "住院诊疗", "<EXAMPLE_NOTE>"],
        ["<EXAMPLE_FIELD_C>", "code", "医疗收费", "<EXAMPLE_NOTE>"],
    ]
    tbl = Table(data, colWidths=[4 * cm, 3 * cm, 4 * cm, 4 * cm])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(tbl)

    doc.build(story)
    return out_path


# ---------------------------------------------------------------------------
# 5) huge_fake.pdf  —— 60 MB 假 PDF 字节（不一定是合法 PDF，仅用于触发 PDF_TOO_LARGE）
# ---------------------------------------------------------------------------


def build_huge_fake_bytes(target_bytes: int = 60 * 1024 * 1024) -> bytes:
    """生成至少 ``target_bytes`` 的假 PDF 字节序列。

    pdf_layout 不在此长度下真正解析字节流，只要字节长度 > max_bytes 就会抛
    ``PdfTooLargeError``。故这里只需拼出足够长的 bytes，无需保证 PDF 结构合法。
    """
    header = b"%PDF-1.4\n"
    pad = b"X" * target_bytes
    return header + pad


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def build_all(here: str | None = None) -> dict[str, str]:
    """构建全部样例，返回 ``{name: path}``。"""
    base = here or HERE
    out_dir = os.path.join(os.path.dirname(base), "..", "data", "examples")
    out_dir = os.path.abspath(out_dir)

    paths = {
        "three_main_pages": build_three_main_pages(os.path.join(out_dir, "three_main_pages.pdf")),
        "five_with_two_attachments": build_five_with_two_attachments(
            os.path.join(out_dir, "five_with_two_attachments.pdf")
        ),
        "scanned_image": build_scanned_image(os.path.join(out_dir, "scanned_image.pdf")),
        "single_table": build_single_table(os.path.join(out_dir, "single_table.pdf")),
    }
    # huge_fake 不写文件，由调用方按需拿字节
    return paths


if __name__ == "__main__":
    paths = build_all()
    for name, p in paths.items():
        size = os.path.getsize(p)
        print(f"{name}: {p} ({size} bytes)")
    fake = build_huge_fake_bytes()
    print(f"huge_fake_bytes: {len(fake)} bytes (in-memory)")