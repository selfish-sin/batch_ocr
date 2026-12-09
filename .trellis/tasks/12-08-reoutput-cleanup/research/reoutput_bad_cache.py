"""批量重出「坏缓存」书（锚点过度集中/全同），逐本记录结果。

只调 run_output（零 OCR）；结构层因坏缓存按 miss 处理会调 1~3 次 LLM。
用法：python reoutput_bad_cache.py [--apply]
不带 --apply 只打印计划。
"""
import sys, os, json, glob, sqlite3, time, traceback

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../.."))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from core.env_loader import load_env
load_env()
from core.generation.llm_structure import anchor_spread_ok


def norm(s):
    return "".join(ch for ch in str(s) if ch.isalnum()).lower()


def collect_bad_books():
    bad = []
    for p in glob.glob("output/structure_cache/*.json"):
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        ok, _ = anchor_spread_ok(d.get("outline") or [])
        if not ok:
            bad.append(d.get("book") or "")
    return [b for b in bad if b]


def match_rows(db, books):
    rows = db._exec(
        "SELECT id, filename, path, total_pages FROM files WHERE status IN ('done','processing')"
    ).fetchall()
    by_norm = [(norm(r["filename"]), dict(r)) for r in rows]
    picked = {}
    for book in books:
        nb = norm(book)
        if not nb:
            continue
        hits = [r for n, r in by_norm if nb and (nb in n or n in nb)]
        if len(hits) == 1:
            picked[hits[0]["id"]] = hits[0]
        elif hits:
            # 多个候选：取页数最接近标题规模无关，取 id 最大（较新）
            picked[max(hits, key=lambda r: r["id"])["id"]] = max(hits, key=lambda r: r["id"])
    return list(picked.values())


def main(apply=False):
    from core.database import Database
    import main as app
    db = Database("output/batch_ocr.db")
    books = collect_bad_books()
    targets = match_rows(db, books)
    print(f"坏缓存书 {len(books)} 本，匹配到 DB 记录 {len(targets)} 条")
    for r in targets:
        print(f"  fid={r['id']} {r['total_pages']}页 {r['filename'][:60]}")
    if not apply:
        db.conn.close()
        return
    out = []
    for i, r in enumerate(targets, 1):
        t0 = time.time()
        item = {"fid": r["id"], "filename": r["filename"], "ok": False}
        try:
            fid, res = app.run_output(db, r["path"], "output", force=True,
                                      formats=["epub"])
            item["ok"] = bool(res and res.get("epub"))
            item["epub"] = (res or {}).get("epub")
        except Exception as e:
            item["error"] = f"{type(e).__name__}: {e}"
            traceback.print_exc()
        item["sec"] = round(time.time() - t0, 1)
        out.append(item)
        print(f"[{i}/{len(targets)}] {'OK' if item['ok'] else 'FAIL'} "
              f"{r['filename'][:50]} ({item['sec']}s)")
        json.dump(out, open(os.path.join(os.path.dirname(__file__),
                                         "reoutput_bad_cache_result.json"),
                            "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    db.conn.close()
    ok = sum(1 for x in out if x["ok"])
    print(f"完成：{ok}/{len(out)} 成功")


if __name__ == "__main__":
    main(apply="--apply" in sys.argv)
