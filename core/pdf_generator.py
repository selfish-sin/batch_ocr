"""
新PDF生成模块
负责：根据OCR/AI文本重新排版生成干净PDF。
"""

from pathlib import Path


def generate_text_pdf(output_dir: str, filename: str, pages: list,
                      use_ai_text: bool = True) -> str:
    """
    生成重新排版的PDF。

    Args:
        output_dir: 输出目录
        filename: 文件名（不含扩展名）
        pages: 数据库页面记录列表
        use_ai_text: 优先使用校对/翻译文本
    """
    import fitz

    out_dir = Path(output_dir) / "pdfs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}_clean.pdf"

    doc = fitz.open()

    for page_data in pages:
        text = ""
        if use_ai_text:
            text = page_data.get("translated_text") or page_data.get("proofread_text") or ""
        if not text:
            text = page_data.get("ocr_text") or ""

        page = doc.new_page(width=595, height=842)  # A4
        title = f"第 {page_data.get('page_num')} 页"
        page.insert_text((50, 50), title, fontsize=16, fontname="china-s")

        rect = fitz.Rect(50, 85, 545, 800)
        page.insert_textbox(
            rect,
            text,
            fontsize=11,
            fontname="china-s",
            lineheight=1.4,
            color=(0, 0, 0),
        )

        # 页码
        page.insert_text(
            (280, 820),
            str(page_data.get("page_num")),
            fontsize=9,
            fontname="helv",
            color=(0.4, 0.4, 0.4)
        )

    doc.save(out_path, garbage=4, deflate=True)
    doc.close()
    return str(out_path)
