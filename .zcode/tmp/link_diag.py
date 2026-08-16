"""第1辑/第4辑/伽达默尔 epubcheck 失败诊断：dump 清洗后章 md 里残留的链接/属性形态。"""
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.env_loader import load_env

load_env()

from core.epub_generator import EpubOptions
from core.generation.pipeline import GenerateOptions, generate

TARGETS = {
    16: "社会批判理论纪事 第1辑",
    1: "社会批判理论纪事 第4辑",
    277: "伽达默尔著作集 新近哲学II",
}

con = sqlite3.connect('output/batch_ocr.db')
con.row_factory = sqlite3.Row

for fid, name in TARGETS.items():
    rows = con.execute("select * from pages where file_id=? order by page_num", (fid,)).fetchall()
    pages = [dict(r) for r in rows]
    out = Path('.zcode/tmp/diag_out')
    out.mkdir(parents=True, exist_ok=True)
    opts = GenerateOptions(
        file_path=f"diag/{name}", cache_dir="output/regression/cache",
        structure="llm", epub=False,
        epub_options=EpubOptions(),
    )
    result = generate(str(out), name, pages, opts, None)
    md = result["md"] or ""
    (out / f"{fid}_full.md").write_text(md, encoding='utf-8')
    print(f"===== fid={fid} {name}: mode={result['report']['structure_mode']} md_chars={len(md)}")
    # 找所有 markdown 链接形态
    for m in re.finditer(r"\[([^\]\n]{0,80})\]\(([^)\n]{0,120})\)", md):
        url = m.group(2)
        print("  inline-link:", repr(m.group(0))[:160])
    # 引用式链接定义 [ref]: url
    for m in re.finditer(r"^\s{0,3}\[([^\]]+)\]:\s*(\S+.*\S?)\s*$", md, re.M):
        print("  ref-def:", repr(m.group(0))[:160])
    # 疑似 attr_list / 花括号属性
    for m in re.finditer(r"\{[a-zA-Z?][^}\n]{0,40}\}", md):
        print("  brace-attr:", repr(m.group(0))[:120])
    print()
