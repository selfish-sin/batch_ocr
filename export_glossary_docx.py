#!/usr/bin/env python
"""Export glossary-export.yaml to a formatted Word document."""
import yaml
import os
import sys

# Add docx-js node module path for the Python-docx alternative
# Since we don't have python-docx installed, let's generate via JS instead
# Actually let's use python-docx if available, otherwise generate HTML first

# Check if python-docx is available
try:
    from docx import Document
    from docx.shared import Inches, Pt, Cm, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml.ns import qn
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

GLOSSARY_PATH = os.path.join(os.path.dirname(__file__), "glossary-export.yaml")
OUTPUT_PATH = os.path.join(os.path.dirname(__file__), "output", "术语库_德中哲学对照.docx")

def load_glossary():
    with open(GLOSSARY_PATH, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data.get("terms", [])

def export_docx(terms):
    doc = Document()
    
    # Page setup
    section = doc.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(2)
    section.right_margin = Cm(2)
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)
    
    # Title
    title = doc.add_heading("德中哲学翻译术语库", level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    
    # Subtitle
    subtitle = doc.add_paragraph()
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = subtitle.add_run(f"共 {len(terms)} 条术语 · 哲学翻译专用")
    run.font.size = Pt(11)
    run.font.color.rgb = RGBColor(100, 100, 100)
    
    doc.add_paragraph()  # spacer
    
    # Create table
    table = doc.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    
    # Set column widths
    for cell in table.columns[0].cells:
        cell.width = Cm(1.2)
    for cell in table.columns[1].cells:
        cell.width = Cm(6.5)
    for cell in table.columns[2].cells:
        cell.width = Cm(6.5)
    
    # Header row
    header_cells = table.rows[0].cells
    headers = ["#", "源词 (DE/EN)", "中文翻译"]
    for i, (cell, text) in enumerate(zip(header_cells, headers)):
        cell.text = ""
        p = cell.paragraphs[0]
        run = p.add_run(text)
        run.bold = True
        run.font.size = Pt(10)
        run.font.color.rgb = RGBColor(255, 255, 255)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        # Set header background
        shading_elm = cell._element.get_or_add_tcPr()
        shading = shading_elm.makeelement(qn('w:shd'), {
            qn('w:fill'): '2F5496',
            qn('w:val'): 'clear'
        })
        shading_elm.append(shading)
    
    # Data rows
    for idx, term in enumerate(terms, 1):
        en = term.get("en", "")
        zh = term.get("zh", "")
        
        row = table.add_row()
        cells = row.cells
        
        # Row number
        cells[0].text = ""
        p = cells[0].paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = p.add_run(str(idx))
        run.font.size = Pt(9)
        run.font.color.rgb = RGBColor(100, 100, 100)
        
        # Source term
        cells[1].text = ""
        p = cells[1].paragraphs[0]
        run = p.add_run(en)
        run.font.size = Pt(9.5)
        
        # Chinese translation
        cells[2].text = ""
        p = cells[2].paragraphs[0]
        run = p.add_run(zh)
        run.font.size = Pt(9.5)
        
        # Alternate row shading
        if idx % 2 == 0:
            for cell in cells:
                shading_elm = cell._element.get_or_add_tcPr()
                shading = shading_elm.makeelement(qn('w:shd'), {
                    qn('w:fill'): 'F2F2F2',
                    qn('w:val'): 'clear'
                })
                shading_elm.append(shading)
        
        # Show progress every 500
        if idx % 500 == 0:
            print(f"  ... {idx}/{len(terms)} 条已处理")
    
    # Save
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    doc.save(OUTPUT_PATH)
    print(f"\n✅ 导出完成: {OUTPUT_PATH}")
    print(f"   共 {len(terms)} 条术语")
    
    # File size
    size_kb = os.path.getsize(OUTPUT_PATH) / 1024
    print(f"   文件大小: {size_kb:.1f} KB")

def main():
    if not HAS_DOCX:
        print("正在安装 python-docx...")
        os.system(f"{sys.executable} -m pip install python-docx -q")
        print("安装完成，请重新运行脚本")
        return
    
    print(f"📖 读取术语库: {GLOSSARY_PATH}")
    terms = load_glossary()
    print(f"   共 {len(terms)} 条术语")
    
    print(f"📝 生成 Word 文档...")
    export_docx(terms)

if __name__ == "__main__":
    main()
