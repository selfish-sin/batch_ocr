"""K3 实跑：温病/福柯/金匮走 v2 管线（真实配置：model_cards + .env 结构层）。"""
import sqlite3
import time

from core.env_loader import load_env

load_env()

from core.epub_generator import EpubOptions
from core.generation.pipeline import GenerateOptions, generate
from core.generation.providers import load_struct_layers

print("layers:", [l.display_name for l in load_struct_layers()], flush=True)
con = sqlite3.connect('output/batch_ocr.db')
con.row_factory = sqlite3.Row
books = {85: "主体的命运-福柯", 314: "温病学", 328: "金匮要略讲义"}
quiet = lambda d: None
for fid, name in books.items():
    rows = con.execute("select * from pages where file_id=? order by page_num", (fid,)).fetchall()
    pages = [dict(r) for r in rows]
    t0 = time.time()
    out = generate("output/k3", name, pages, GenerateOptions(
        file_path=f"books/{name}.pdf", cache_dir="output/k3/cache",
        save_report_path=f"output/k3/reports/{name}.json",
        epub_options=EpubOptions(),
    ), quiet)
    r = out["report"]
    print(f"== {name}: {time.time()-t0:.0f}s mode={r['structure_mode']} "
          f"overall={r['quality']['overall']} cache={r['cache_hit']} "
          f"ratio={r['conservation']['ratio']} epubcheck={r['epubcheck']['pass']}({str(r['epubcheck']['message'])[:40]}) "
          f"chapters={len(r['chapters'])} llm_calls={len(r['llm_calls'])} "
          f"reasons={r.get('review_reasons')}", flush=True)
    print("   章:", [c['title'] for c in r['chapters']][:30], flush=True)
print("K3 DONE", flush=True)
