"""全量只读体检：扫描 output/books/epub 下所有 EPUB 的结构与污染指标。

用法：python audit_epub.py <repo_root>
输出：同目录 audit_epub.json + 控制台摘要。只读，不改任何成品。
"""
import sys, os, re, json, glob, zipfile, html

BACKSLASH = chr(92)
U_ESCAPE_RE = re.compile(re.escape(BACKSLASH) + r"u[0-9a-fA-F]{4}")
POLL = "The Ground Truth"


def chapter_metrics(z):
    names = [n for n in z.namelist() if n.startswith("OEBPS/Text/chapter-")]
    sizes, raw = [], ""
    for n in names:
        s = z.read(n).decode("utf-8", errors="replace")
        raw += s
        m = re.search(r"<body[^>]*>(.*?)</body>", s, re.S)
        b = m.group(1) if m else ""
        sizes.append(len(re.sub(r"\s+", "", html.unescape(re.sub(r"<[^>]+>", "", b)))))
    return names, sizes, raw


def main(root):
    rows = []
    for p in sorted(glob.glob(os.path.join(root, "output", "books", "epub", "*.epub"))):
        try:
            z = zipfile.ZipFile(p)
        except Exception as e:
            rows.append({"file": os.path.basename(p), "error": str(e)})
            continue
        names, sizes, raw = chapter_metrics(z)
        opf = z.read("OEBPS/content.opf").decode("utf-8", errors="replace") if "OEBPS/content.opf" in z.namelist() else ""
        nav = z.read("OEBPS/nav.xhtml").decode("utf-8", errors="replace") if "OEBPS/nav.xhtml" in z.namelist() else ""
        plain = html.unescape(re.sub(r"<[^>]+>", "", raw))
        rows.append({
            "file": os.path.basename(p),
            "chapters": len(names),
            "total_chars": sum(sizes),
            "min_ch": min(sizes) if sizes else 0,
            "max_ch": max(sizes) if sizes else 0,
            "shell_chapters": sum(1 for s in sizes if s < 100),
            "huge_chapters": sum(1 for s in sizes if s > 30000),
            "pollution": raw.count(POLL),
            "json_residue": raw.count("filename_decoded") + raw.count('"md5"'),
            "u_escape": len(U_ESCAPE_RE.findall(plain)),
            "math_tags": raw.count("<math"),
            "nav_ol": len(re.findall(r"<ol>", nav)),
            "creator": bool(re.search(r"<dc:creator>[^<]+</dc:creator>", opf)),
            "spine": len(re.findall(r"<itemref ", opf)),
        })
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_epub.json")
    json.dump(rows, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    print("scanned EPUBs:", len(rows))
    shell = [x for x in rows if x.get("shell_chapters", 0) >= 2]
    print("shell>=2章:", len(shell))
    for x in sorted(shell, key=lambda y: -y["shell_chapters"])[:20]:
        print(f"  {x['shell_chapters']:2d}壳/{x['chapters']:2d}章 max={x['max_ch']:6d} {x['file'][:55]}")
    huge = [x for x in rows if x.get("huge_chapters", 0) >= 1]
    print("存在>3万字大章:", len(huge))
    residue = [x for x in rows if x.get("json_residue", 0) > 0 or x.get("u_escape", 0) > 20]
    print("JSON/转义残渣:", len(residue))
    for x in residue[:20]:
        print(f"  json={x['json_residue']:3d} u={x['u_escape']:4d} math={x['math_tags']:3d} {x['file'][:55]}")
    poll = [x for x in rows if x.get("pollution", 0) > 0]
    print("GroundTruth污染:", len(poll))
    print("无 creator:", sum(1 for x in rows if not x.get("creator")))
    mismatch = [(x["file"][:45], x["spine"], x["chapters"]) for x in rows
                if x.get("spine") != x.get("chapters")]
    print("spine!=章数:", len(mismatch), mismatch[:10])
    print("nav 有嵌套ol:", sum(1 for x in rows if x.get("nav_ol", 0) > 1))
    print("输出:", out_path)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
