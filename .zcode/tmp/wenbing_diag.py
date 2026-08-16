"""温病学结构段诊断（真实配置路径：load_struct_layers → cascade）。"""
import sqlite3
import time

from core.env_loader import load_env

load_env()

from core.generation.evidence import collect_evidence
from core.generation.llm_structure import recover_structure
from core.generation.providers import LLMCascade, load_struct_layers
from core.output_manager import _collect_page_blocks

con = sqlite3.connect('output/batch_ocr.db')
con.row_factory = sqlite3.Row
rows = con.execute("select * from pages where file_id=314 order by page_num").fetchall()
blocks = _collect_page_blocks([dict(r) for r in rows])
ev = collect_evidence(blocks)

cascade = LLMCascade(load_struct_layers())
print("layers:", [l.display_name for l in cascade.layers])
t0 = time.time()
r = recover_structure("温病学（第4版）", ev, blocks, cascade)
print(f"ok: {r['ok']} mode: {r['mode']} error: {r['error']} elapsed: {time.time()-t0:.0f}s")
for c in r["llm_calls"]:
    print("call:", {k: c[k] for k in ("layer", "attempt", "ok", "returned", "matched",
                                      "error_type")})
    if c.get("dropped"):
        print("  dropped:", c["dropped"][:10])
print("outline:", [(e["title"], e["level"], e["anchor_page"]) for e in r["outline"]][:25])
