"""深挖体检：结构缓存锚点、nav 嵌套、元数据、空壳章根因。只读。"""
import sys, os, re, json, glob, zipfile, sqlite3

ROOT = sys.argv[1] if len(sys.argv) > 1 else "."
BACKSLASH = chr(92)


def nav_toc_metrics(nav):
    """只统计 toc 内的 ol 层数与二级条目数。"""
    m = re.search(r'<nav[^>]*epub:type="toc"[^>]*>(.*?)</nav>', nav, re.S)
    toc = m.group(1) if m else ""
    depth = toc.count("<ol>")
    nested = len(re.findall(r"<ol>\s*<li>\s*<a[^>]*>[^<]*</a>(?:(?!</ol>).)*?<ol>", toc, re.S))
    return depth, len(re.findall(r"<li>", toc)), nested


def main():
    rows = json.load(open(os.path.join(ROOT, ".trellis/tasks/12-08-doc-generation-quality-hardening/research/audit_epub.json"), encoding="utf-8"))
    by_file = {r["file"]: r for r in rows}

    # ── nav 精确层次 ──
    no_nest = []
    for p in sorted(glob.glob(os.path.join(ROOT, "output/books/epub/*.epub"))):
        try:
            z = zipfile.ZipFile(p)
            nav = z.read("OEBPS/nav.xhtml").decode("utf-8", errors="replace")
        except Exception:
            continue
        depth, lis, nested = nav_toc_metrics(nav)
        name = os.path.basename(p)
        if depth <= 1 and lis >= 10:
            no_nest.append((name, lis, by_file.get(name, {}).get("total_chars", 0)))
    print(f"单层平铺目录(>=10条): {len(no_nest)}")
    for x in no_nest[:25]:
        print(f"  {x[1]:4d}条 {x[2]:7d}字 {x[0][:55]}")

    # ── 结构缓存锚点分布 ──
    caches = glob.glob(os.path.join(ROOT, "output/structure_cache/*.json"))
    print(f"\n结构缓存文件: {len(caches)}")
    dup_anchor = 0
    all_one = 0
    samples = []
    for p in caches:
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        ol = d.get("outline") or []
        anchors = [e.get("anchor_page") for e in ol if isinstance(e, dict)]
        anchors = [a for a in anchors if isinstance(a, int)]
        if len(anchors) >= 3:
            if len(set(anchors)) == 1:
                all_one += 1
                samples.append((os.path.basename(p), len(anchors), anchors[0], [e.get("title", "")[:20] for e in ol[:3]]))
            elif len(set(anchors)) < len(anchors) * 0.5:
                dup_anchor += 1
    print(f"  锚点全相同: {all_one} | 锚点重复>50%: {dup_anchor}")
    for s in samples[:10]:
        print(f"    {s[1]}条全锚点={s[2]} {s[3]} <- {s[0][:20]}")

    # ── 元数据缺失 ──
    import collections
    no_creator = [r["file"] for r in rows if not r.get("creator")]
    print(f"\n无 creator: {len(no_creator)}")
    for f in no_creator[:10]:
        print("  ", f[:65])

    # ── DB：污染页与引擎分布 ──
    con = sqlite3.connect(f"file:{os.path.join(ROOT, 'output/batch_ocr.db')}?mode=ro", uri=True)
    cur = con.cursor()
    poll = cur.execute(
        "SELECT ocr_engine, COUNT(*), COUNT(DISTINCT file_id) FROM pages "
        "WHERE ocr_text LIKE '%The Ground Truth%' OR ocr_md_text LIKE '%The Ground Truth%' "
        "GROUP BY ocr_engine").fetchall()
    print("\nDB 污染页按引擎:", poll)
    jsonp = cur.execute(
        "SELECT COUNT(*), COUNT(DISTINCT file_id) FROM pages WHERE ocr_text LIKE '%filename_decoded%'").fetchall()
    print("DB JSON 残渣页:", jsonp)
    # 中文占比极低的 pdf_text 页（附件/版权信息页候选）
    low_zh = cur.execute(
        "SELECT file_id, page_num, length(ocr_text) FROM pages "
        "WHERE ocr_engine='pdf_text' AND length(ocr_text)>200").fetchall()
    con.close()
    print("pdf_text 长页(>200字):", len(low_zh))
    print("\n完成")


if __name__ == "__main__":
    main()
