"""
PDF文本层嵌入模块
负责：把OCR结果作为不可见文本层写回PDF，让扫描PDF可搜索、可复制。
"""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def create_searchable_pdf(input_pdf: str, output_pdf: str, pages: list,
                          render_dpi: int = 300) -> str:
    """
    生成可搜索PDF

    Args:
        input_pdf: 原PDF路径
        output_pdf: 输出PDF路径
        pages: 数据库页面记录列表，需包含 page_num、ocr_words_json、ocr_text
        render_dpi: OCR时PDF转图片的DPI，用于坐标缩放

    Returns:
        输出PDF路径
    """
    import fitz  # PyMuPDF

    input_pdf = str(input_pdf)
    output_pdf = str(output_pdf)
    Path(output_pdf).parent.mkdir(parents=True, exist_ok=True)

    doc = fitz.open(input_pdf)
    page_map = {int(p["page_num"]): p for p in pages}
    scale = 72.0 / float(render_dpi)

    for page_index in range(doc.page_count):
        page_num = page_index + 1
        page = doc[page_index]
        page_data = page_map.get(page_num)
        if not page_data:
            continue

        words_json = page_data.get("ocr_words_json")
        if not words_json:
            # 没有坐标时，退化为在页面左上角写入整页透明文本
            _insert_fallback_text(page, page_data.get("ocr_text") or "")
            continue

        try:
            words = json.loads(words_json)
        except Exception:
            words = []

        for word in words:
            text = (word.get("text") or "").strip()
            bbox = word.get("bbox") or []
            if not text or len(bbox) != 4:
                continue

            x0, y0, x1, y1 = [float(v) * scale for v in bbox]
            rect = fitz.Rect(x0, y0, x1, y1)

            if rect.width <= 0 or rect.height <= 0:
                continue

            # 字体大小按OCR框高度估计，限制一下避免异常
            fontsize = max(4, min(24, rect.height * 0.75))

            try:
                # 用 1% 透明度文本层。
                # 之前 render_mode=3 在部分扫描PDF里可见性没问题，但 PyMuPDF 提取不到；
                # 这种方式更稳：肉眼基本看不见，但PDF搜索/复制能读到。
                page.insert_text(
                    (x0, max(y0 + fontsize, y1)),
                    text,
                    fontsize=fontsize,
                    fontname=_font_for_text(text),
                    color=(0, 0, 0),
                    fill_opacity=0.01,
                    overlay=True,
                )
            except Exception as e:
                logger.debug(f"嵌入文字失败 page={page_num}, text={text[:20]}: {e}")

    # garbage=4 清理无用对象，deflate压缩
    doc.save(output_pdf, garbage=4, deflate=True)
    doc.close()
    return output_pdf


def _font_for_text(text: str) -> str:
    """按文本选择字体：中文用内置 CJK，英文用 helv 更稳。"""
    if any("一" <= ch <= "鿿" for ch in text):
        return "china-s"
    return "helv"


def _insert_fallback_text(page, text: str):
    """没有坐标时的兜底嵌入"""
    import fitz

    if not text:
        return

    rect = fitz.Rect(36, 36, page.rect.width - 36, page.rect.height - 36)
    try:
        page.insert_textbox(
            rect,
            text,
            fontsize=8,
            fontname=_font_for_text(text),
            color=(0, 0, 0),
            fill_opacity=0.01,
            overlay=True,
        )
    except Exception as e:
        logger.debug(f"兜底文本嵌入失败: {e}")


def verify_searchable_pdf(pdf_path: str, expected_text: str = None) -> dict:
    """
    验证PDF是否可搜索：用PyMuPDF提取文本。
    """
    import fitz

    doc = fitz.open(pdf_path)
    text = "\n".join(page.get_text() for page in doc)
    doc.close()

    result = {
        "text_length": len(text.strip()),
        "searchable": len(text.strip()) > 0,
        "sample": text.strip()[:300]
    }

    if expected_text:
        result["contains_expected"] = expected_text in text

    return result
