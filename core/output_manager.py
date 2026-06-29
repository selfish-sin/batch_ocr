"""
输出管理模块
负责：AI结果文档、HTML报告、简易DOCX输出。
"""

import html
from pathlib import Path
from datetime import datetime


def save_ai_markdown(output_dir: str, filename: str, ai_pages: list) -> str:
    """保存AI校对/翻译结果为Markdown"""
    out_dir = Path(output_dir) / "translations"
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
    """保存AI校对/翻译结果为DOCX"""
    out_dir = Path(output_dir) / "translations"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{filename}_ai.docx"

    try:
        from docx import Document
    except ImportError:
        return ""

    doc = Document()
    doc.add_heading(f"{filename} AI处理结果", level=1)

    for item in ai_pages:
        doc.add_heading(f"第 {item['page_num']} 页", level=2)
        quality = item.get("quality") or {}
        doc.add_paragraph(f"模式：{item.get('mode', '')}")
        if quality:
            doc.add_paragraph(f"质量评分：{quality.get('score', '')}/100")
        for para in (item.get("text", "") or "").split("\n"):
            if para.strip():
                doc.add_paragraph(para)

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
