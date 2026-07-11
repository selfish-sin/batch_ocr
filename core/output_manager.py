"""
输出管理模块
负责：AI结果文档、HTML报告、简易DOCX输出、高质量Markdown输出。
"""

import html
from pathlib import Path
from datetime import datetime


def save_markdown_output(output_dir: str, filename: str, pages: list) -> str:
    """生成高质量 Markdown 输出。

    - 文本优先级：proofread_text（中文校订）> translated_text（外文中译）
      > ocr_md_text（GLM Markdown 原始）> ocr_text（纯文本兜底）
      这样保证中文文件出中文校订版、外文文件出中译版，原文/英文不会盖住成果。
    - 输出目录：output/markdown/{filename}.md
      （v4.2 起从 translations/ 拆出来，避免与「英→中翻译产物」语义混淆）
    """
    out_dir = Path(output_dir) / "markdown"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}.md"

    has_md = any((p.get("ocr_md_text") or "").strip() for p in pages)
    used_translation = any((p.get("translated_text") or "").strip() for p in pages)
    total = len(pages)

    lines = []
    # YAML frontmatter：标注来源，方便用户区分这是原文还是译文
    if used_translation:
        source_label = "AI 翻译（外文→中文）"
    elif has_md:
        source_label = "GLM Markdown"
    else:
        source_label = "OCR + AI 校订"
    lines.append("---")
    lines.append(f"title: {filename}")
    lines.append(f"date: {datetime.now().strftime('%Y-%m-%d')}")
    lines.append(f"pages: {total}")
    lines.append(f"source: {source_label}")
    lines.append("---")
    lines.append("")

    for p in pages:
        pn = p.get("page_num", 0)

        # 文本优先级核心逻辑：
        #   proofread_text 与 translated_text 不能同时信。
        #   旧版 main.py 在外文文件上把 proofread 跑成了"原文格式整理"，
        #   导致 proofread_text 里存的是英文。MD 输出必须用译文而不是这种 proofread。
        #   规则：如果该页有 translated_text（外文中译），就用译文；
        #         否则才用 proofread_text（中文文件校订产物）。
        translated = (p.get("translated_text") or "").strip()
        proofed = (p.get("proofread_text") or "").strip()

        if translated:
            text = translated
        elif proofed:
            text = proofed
        else:
            text = ""

        if text:
            lines.append(f"## 第 {pn} 页")
            lines.append("")
            for para in text.split("\n"):
                para = para.strip()
                if para:
                    lines.append(para)
                    lines.append("")
        else:
            # 没有 AI 成果时，回退到 GLM 原始 Markdown 或 OCR 纯文本
            md_text = (p.get("ocr_md_text") or "").strip()
            if md_text:
                lines.append(md_text)
            else:
                raw = (p.get("ocr_text") or "").strip()
                if not raw:
                    continue
                lines.append(f"## 第 {pn} 页")
                lines.append("")
                for para in raw.split("\n"):
                    para = para.strip()
                    if para:
                        lines.append(para)
                        lines.append("")

        lines.append("")
        lines.append("---")
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return str(out_path)


def save_ai_markdown(output_dir: str, filename: str, ai_pages: list) -> str:
    """保存AI校对/翻译结果为Markdown。

    输出目录：output/markdown/{filename}_ai.md
    """
    out_dir = Path(output_dir) / "markdown"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}_ai.md"

    lines = [f"# {filename} AI处理结果", ""]
    for item in ai_pages:
        lines.append(f"## 第 {item['page_num']} 页")
        lines.append("")
        lines.append(f"- 模式：{item.get('mode', '')}")
        quality = item.get("quality") or {}
        if quality:
            lines.append(f"- 质量评分：{quality.get('score', '')}/100")
        lines.append("")
        lines.append(item.get("text", ""))
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return str(out_path)


def save_ai_docx(output_dir: str, filename: str, ai_pages: list) -> str:
    """保存AI校对/翻译结果为DOCX（出版级：中文字体、页眉页脚、脚注上标）

    输出目录：output/docx/{filename}_ai.docx
    """
    out_dir = Path(output_dir) / "docx"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}_ai.docx"

    try:
        from docx import Document
        from docx.shared import Pt, Cm, RGBColor
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml.ns import qn
        import re
    except ImportError:
        return ""

    doc = Document()

    # 设置正文字体为宋体
    style = doc.styles['Normal']
    style.font.name = 'SimSun'
    style.font.size = Pt(11)
    style.element.rPr.rFonts.set(qn('w:eastAsia'), '宋体')

    # 页眉
    section = doc.sections[0]
    section.top_margin = Cm(2.5)
    section.bottom_margin = Cm(2.5)
    header = section.header
    header_para = header.paragraphs[0]
    header_para.text = f"{filename} — AI 处理结果"
    header_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in header_para.runs:
        run.font.size = Pt(8)
        run.font.color.rgb = RGBColor(0x88, 0x88, 0x88)

    # 页脚：页码
    footer = section.footer
    footer_para = footer.paragraphs[0]
    footer_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    # 插入页码字段
    run = footer_para.add_run()
    run.font.size = Pt(9)
    fldChar1 = run.element.makeelement(qn('w:fldChar'), {qn('w:fldCharType'): 'begin'})
    instrText = run.element.makeelement(qn('w:instrText'), {})
    instrText.text = 'PAGE'
    fldChar2 = run.element.makeelement(qn('w:fldChar'), {qn('w:fldCharType'): 'end'})
    run.element.append(fldChar1)
    run.element.append(instrText)
    run.element.append(fldChar2)

    doc.add_heading(f"{filename}", level=1)
    doc.add_paragraph(f"AI 处理结果（共 {len(ai_pages)} 页）").alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_page_break()

    # 脚注收集
    all_footnotes = []

    for item in ai_pages:
        page_num = item.get("page_num", 0)
        doc.add_heading(f"第 {page_num} 页", level=2)

        quality = item.get("quality") or {}
        meta = doc.add_paragraph()
        meta_run = meta.add_run(f"模式：{item.get('mode', '')}")
        meta_run.font.size = Pt(9)
        meta_run.font.color.rgb = RGBColor(0x88, 0x88, 0x88)
        if quality:
            meta2 = doc.add_paragraph()
            mr2 = meta2.add_run(f"质量评分：{quality.get('score', '')}/100")
            mr2.font.size = Pt(9)
            mr2.font.color.rgb = RGBColor(0x88, 0x88, 0x88)

        text = item.get("text", "") or ""

        # 识别脚注标记 [1] [2] 等，转上标
        footnote_pattern = re.compile(r'\[(\d+)\]')
        fn_counter = len(all_footnotes)

        for para_text in text.split("\n"):
            if not para_text.strip():
                continue
            para = doc.add_paragraph()
            # 按脚注标记分段
            parts = footnote_pattern.split(para_text)
            # parts: [text, fn_num, text, fn_num, ...]
            for i, part in enumerate(parts):
                if i % 2 == 0:
                    # 正文
                    if part:
                        run = para.add_run(part)
                        run.font.name = 'SimSun'
                        run.element.rPr.rFonts.set(qn('w:eastAsia'), '宋体')
                else:
                    # 脚注编号
                    fn_counter += 1
                    fn_num = int(part)
                    all_footnotes.append((fn_counter, fn_num, page_num))
                    run = para.add_run(f"[{fn_counter}]")
                    run.font.superscript = True
                    run.font.size = Pt(9)
                    run.font.color.rgb = RGBColor(0x00, 0x00, 0xFF)

        doc.add_paragraph()  # 页间空行

    # 脚注列表（如果有）
    if all_footnotes:
        doc.add_page_break()
        doc.add_heading("脚注标记索引", level=2)
        idx_para = doc.add_paragraph()
        idx_run = idx_para.add_run("（以下为正文中识别到的 [原文脚注编号] 位置索引）")
        idx_run.font.size = Pt(9)
        idx_run.font.color.rgb = RGBColor(0x88, 0x88, 0x88)

        for seq, orig_num, page in all_footnotes:
            p = doc.add_paragraph()
            r = p.add_run(f"[{seq}]")
            r.font.superscript = True
            r.font.color.rgb = RGBColor(0x00, 0x00, 0xFF)
            p.add_run(f"  原文脚注 [{orig_num}]，出现在第 {page} 页")

    doc.save(out_path)
    return str(out_path)


def generate_html_report(output_dir: str, filename: str, file_result: dict,
                         stats: dict = None, ai_pages: list = None) -> str:
    """生成HTML可视化报告"""
    out_dir = Path(output_dir) / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}_report.html"

    ai_pages = ai_pages or []
    stats = stats or {}

    ai_rows = []
    for item in ai_pages:
        quality = item.get("quality") or {}
        issues = "<br>".join(html.escape(x) for x in quality.get("issues", []))
        ai_rows.append(f"""
        <tr>
          <td>{item.get('page_num')}</td>
          <td>{html.escape(item.get('mode', ''))}</td>
          <td>{quality.get('score', '')}</td>
          <td>{issues}</td>
        </tr>
        """)

    content = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{html.escape(filename)} 处理报告</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, 'Microsoft YaHei', sans-serif; margin: 32px; background: #f6f8fa; }}
.card {{ background: white; border-radius: 12px; padding: 24px; margin-bottom: 18px; box-shadow: 0 2px 10px rgba(0,0,0,.06); }}
h1 {{ margin-top: 0; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ border-bottom: 1px solid #eee; padding: 10px; text-align: left; }}
th {{ background: #fafafa; }}
.ok {{ color: #0a7f31; font-weight: bold; }}
.warn {{ color: #9a6700; font-weight: bold; }}
code {{ background: #f1f3f5; padding: 2px 6px; border-radius: 4px; }}
</style>
</head>
<body>
<div class="card">
  <h1>批量OCR处理报告</h1>
  <p>文件：<code>{html.escape(filename)}</code></p>
  <p>生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
</div>

<div class="card">
  <h2>处理结果</h2>
  <table>
    <tr><th>项目</th><th>值</th></tr>
    <tr><td>状态</td><td>{html.escape(str(file_result.get('status', '')))}</td></tr>
    <tr><td>页数</td><td>{file_result.get('pages', '')}</td></tr>
    <tr><td>耗时</td><td>{html.escape(str(file_result.get('time', '')))}</td></tr>
    <tr><td>文本输出</td><td><code>{html.escape(str(file_result.get('output', '')))}</code></td></tr>
    <tr><td>可搜索PDF</td><td><code>{html.escape(str(file_result.get('searchable_pdf', '') or ''))}</code></td></tr>
    <tr><td>重新排版PDF</td><td><code>{html.escape(str(file_result.get('clean_pdf', '') or ''))}</code></td></tr>
    <tr><td>AI Markdown</td><td><code>{html.escape(str(file_result.get('ai_markdown', '') or ''))}</code></td></tr>
    <tr><td>AI DOCX</td><td><code>{html.escape(str(file_result.get('ai_docx', '') or ''))}</code></td></tr>
  </table>
</div>

<div class="card">
  <h2>异常与兜底统计</h2>
  <table>
    <tr><th>项目</th><th>值</th></tr>
    <tr><td>失败页</td><td>{html.escape(str(file_result.get('errors', [])))}</td></tr>
    <tr><td>GLM失败转本地</td><td>{html.escape(str(file_result.get('fallback_pages', [])))}</td></tr>
    <tr><td>敏感内容本地处理</td><td>{html.escape(str(file_result.get('sensitive_fallback_pages', [])))}</td></tr>
    <tr><td>网络错误本地处理</td><td>{html.escape(str(file_result.get('network_fallback_pages', [])))}</td></tr>
  </table>
</div>

<div class="card">
  <h2>AI质量评分</h2>
  <table>
    <tr><th>页码</th><th>模式</th><th>评分</th><th>问题</th></tr>
    {''.join(ai_rows) if ai_rows else '<tr><td colspan="4">未启用AI处理</td></tr>'}
  </table>
</div>
</body>
</html>
"""
    out_path.write_text(content, encoding="utf-8")
    return str(out_path)
