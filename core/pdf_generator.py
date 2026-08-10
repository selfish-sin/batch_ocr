"""
新PDF生成模块
负责：根据OCR/AI文本重新排版生成干净PDF（出版级）。
支持：中文字体（宋体）、页眉页脚、书签。
"""

from pathlib import Path
import os
import logging

logger = logging.getLogger(__name__)


def _find_chinese_font(candidates=None):
    """查找可用的中文字体文件，返回 (path, fontname)"""
    if candidates is None:
        candidates = [
            (r"C:\Windows\Fonts\simsun.ttc", "宋体"),
            (r"C:\Windows\Fonts\msyh.ttc", "微软雅黑"),
            (r"C:\Windows\Fonts\simhei.ttf", "黑体"),
            (r"/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", "Noto"),
            (r"/System/Library/Fonts/PingFang.ttc", "苹方"),
        ]
    for path, name in candidates:
        if os.path.exists(path):
            return path, name
    return None, None


def generate_text_pdf(output_dir: str, filename: str, pages: list,
                      use_ai_text: bool = True) -> str:
    """
    生成重新排版的PDF（出版级，A4、宋体14pt、首行缩进、标准页边距）。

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

    # 查找中文字体
    font_path, font_name = _find_chinese_font()

    # ─── 出版级排版参数 ───
    A4_W, A4_H = 595.28, 841.89  # A4 点数
    MARGIN_T = 60    # 上边距 ~21mm → 页眉在 40pt 处
    MARGIN_B = 65    # 下边距 ~23mm → 页脚在 810pt 处
    MARGIN_L = 72    # 左边距 ~25mm
    MARGIN_R = 62    # 右边距 ~22mm
    BODY_SIZE = 14   # 正文四号
    LINE_HEIGHT = 1.3  # 略松一点适配中文
    BODY_W = A4_W - MARGIN_L - MARGIN_R  # 正文宽度
    INDENT = BODY_SIZE * 2  # 首行缩进 2em = 28pt

    doc = fitz.open()
    total_pages = len(pages)
    # 书签：只收结构标题，不用「第 N 页」
    toc_entries = []
    try:
        from core.text_utils import classify_heading, _MD_HEADING_RE, _PAGE_NOISE_RE
    except Exception:
        classify_heading = None
        _MD_HEADING_RE = None
        _PAGE_NOISE_RE = None

    for idx, page_data in enumerate(pages):
        text = ""
        if use_ai_text:
            text = page_data.get("translated_text") or page_data.get("proofread_text") or ""
        if not text:
            text = page_data.get("ocr_md_text") or page_data.get("ocr_text") or ""

        page_num = page_data.get("page_num", idx + 1)
        page = doc.new_page(width=A4_W, height=A4_H)

        # 从本页文本抽标题作书签（跳过页码噪声）
        if text and classify_heading is not None:
            for line in str(text).splitlines():
                line = line.strip()
                if not line:
                    continue
                title = line
                if _MD_HEADING_RE is not None:
                    m = _MD_HEADING_RE.match(line)
                    if m:
                        title = m.group(2).strip()
                if _PAGE_NOISE_RE is not None and _PAGE_NOISE_RE.match(title):
                    continue
                is_h, level = classify_heading(title)
                if is_h:
                    toc_entries.append([max(1, min(3, level)), title, idx + 1])

        # ─── 页眉 ───
        header = f"{filename}  ·  第 {page_num} 页 / 共 {total_pages} 页"
        try:
            if font_path:
                page.insert_text(
                    (MARGIN_L, 38), header,
                    fontname="F0", fontfile=font_path,
                    fontsize=8, color=(0.45, 0.45, 0.45)
                )
            else:
                page.insert_text(
                    (MARGIN_L, 38), header,
                    fontname="china-s", fontsize=8, color=(0.45, 0.45, 0.45)
                )
        except Exception:
            pass
        page.draw_line(fitz.Point(MARGIN_L, 46), fitz.Point(A4_W - MARGIN_R, 46),
                       color=(0.75, 0.75, 0.75), width=0.5)

        # ─── 正文 ───
        # 对中文段落做首行缩进处理：每条独立段落前加两个全角空格
        paragraphs = text.split('\n')
        indented_lines = []
        for para in paragraphs:
            para = para.strip()
            if not para:
                indented_lines.append('')
            elif para.startswith('　　') or para.startswith('  '):
                indented_lines.append(para)
            else:
                indented_lines.append('　　' + para)  # 两个全角空格 ≈ 2em
        body_text = '\n'.join(indented_lines)

        rect = fitz.Rect(MARGIN_L, 58, A4_W - MARGIN_R, A4_H - MARGIN_B + 14)
        try:
            if font_path:
                page.insert_textbox(
                    rect, body_text,
                    fontsize=BODY_SIZE,
                    fontname="F0", fontfile=font_path,
                    lineheight=LINE_HEIGHT,
                    color=(0.05, 0.05, 0.05),
                )
            else:
                page.insert_textbox(
                    rect, body_text,
                    fontsize=BODY_SIZE,
                    fontname="china-s",
                    lineheight=LINE_HEIGHT,
                    color=(0.05, 0.05, 0.05),
                )
        except Exception as e:
            logger.warning(f"第{page_num}页文本插入失败: {e}")
            # 兜底：逐行插入
            y = 58
            for line in body_text.split('\n'):
                if y > A4_H - MARGIN_B:
                    break
                try:
                    if font_path:
                        page.insert_text((MARGIN_L, y), line, fontsize=BODY_SIZE,
                                         fontname="F0", fontfile=font_path)
                    else:
                        page.insert_text((MARGIN_L, y), line, fontsize=BODY_SIZE,
                                         fontname="china-s")
                except Exception:
                    pass
                y += BODY_SIZE * LINE_HEIGHT + 2

        # ─── 页脚 ───
        page.draw_line(fitz.Point(MARGIN_L, A4_H - MARGIN_B + 10),
                       fitz.Point(A4_W - MARGIN_R, A4_H - MARGIN_B + 10),
                       color=(0.75, 0.75, 0.75), width=0.5)
        footer = f"— {page_num} —"
        try:
            if font_path:
                page.insert_text(
                    ((A4_W - 40) / 2, A4_H - 22), footer,
                    fontname="F0", fontfile=font_path,
                    fontsize=9, color=(0.35, 0.35, 0.35)
                )
            else:
                page.insert_text(
                    ((A4_W - 40) / 2, A4_H - 22), footer,
                    fontname="helv", fontsize=9, color=(0.35, 0.35, 0.35)
                )
        except Exception:
            page.insert_text(((A4_W - 40) / 2, A4_H - 22), footer,
                             fontsize=9, color=(0.35, 0.35, 0.35))

    if toc_entries:
        try:
            doc.set_toc(toc_entries)
        except Exception as e:
            logger.warning(f"书签设置失败: {e}")

    doc.save(out_path, garbage=4, deflate=True)
    doc.close()
    logger.info(f"生成排版PDF: {out_path} ({total_pages}页, 字体={font_name or 'china-s'} 字号={BODY_SIZE}pt)")
    return str(out_path)
