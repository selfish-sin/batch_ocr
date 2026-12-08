"""交叉体检：空壳章↔锚点重复、平铺目录↔MD小节标题、脚注规模。只读。"""
import sys, os, re, json, glob, zipfile, html

ROOT = sys.argv[1] if len(sys.argv) > 1 else "."


def main():
    audit = json.load(open(os.path.join(ROOT, ".trellis/tasks/12-08-doc-generation-quality-hardening/research/audit_epub.json"), encoding="utf-8"))
    by_file = {r["file"]: r for r in audit}

    # 1) 空壳章的书：MD 里是否有 ### 小节（说明结构本可更细）
    shell_books = [r["file"] for r in audit if r.get("shell_chapters", 0) >= 2]
    print(f"空壳书 {len(shell_books)} 本，检查其 MD 小节标题：")
    md_dir = os.path.join(ROOT, "output/books/markdown")
    no_md = 0
    with_h3 = 0
    samples = []
    for f in shell_books[:40]:
        stem = f[:-5]
        md_path = os.path.join(md_dir, stem + ".md")
        if not os.path.exists(md_path):
            no_md += 1
            continue
        t = open(md_path, encoding="utf-8", errors="replace").read()
        h2 = len(re.findall(r"(?m)^##\s+", t))
        h3 = len(re.findall(r"(?m)^###\s+", t))
        if h3:
            with_h3 += 1
        samples.append((f[:45], h2, h3))
    print(f"  抽查40本: 无MD={no_md}, 有###={with_h3}")
    for s in samples[:12]:
        print(f"    h2={s[1]:3d} h3={s[2]:3d} {s[0]}")

    # 2) 平铺目录的书：MD 里 ## 数量（>=10 说明章多但 nav 没嵌套正常；有 ### 却平铺才是缺陷）
    flat = []
    for p in sorted(glob.glob(os.path.join(ROOT, "output/books/epub/*.epub"))):
        try:
            z = zipfile.ZipFile(p)
            nav = z.read("OEBPS/nav.xhtml").decode("utf-8", errors="replace")
        except Exception:
            continue
        m = re.search(r'<nav[^>]*epub:type="toc"[^>]*>(.*?)</nav>', nav, re.S)
        toc = m.group(1) if m else ""
        depth = toc.count("<ol>")
        lis = len(re.findall(r"<li>", toc))
        if depth <= 1 and lis >= 10:
            stem = os.path.basename(p)[:-5]
            md_path = os.path.join(md_dir, stem + ".md")
            h3 = 0
            if os.path.exists(md_path):
                t = open(md_path, encoding="utf-8", errors="replace").read()
                h3 = len(re.findall(r"(?m)^###\s+", t))
            flat.append((os.path.basename(p), lis, h3))
    print(f"\n平铺目录 {len(flat)} 本，其中有 ### 小节却平铺: {sum(1 for x in flat if x[2] >= 3)}")
    for x in flat[:15]:
        print(f"  {x[1]:4d}条 h3={x[2]:3d} {x[0][:55]}")

    # 3) 脚注规模抽样（圈码）
    print("\n脚注圈码抽样（前15本大书）：")
    big = sorted([r for r in audit if r.get("total_chars", 0) > 100000], key=lambda r: -r["total_chars"])[:15]
    for r in big:
        p = os.path.join(ROOT, "output", "books", "epub", r["file"])
        try:
            z = zipfile.ZipFile(p)
            raw = "".join(z.read(n).decode("utf-8", errors="replace") for n in z.namelist() if n.startswith("OEBPS/Text/chapter-"))
        except Exception:
            continue
        circles = len(re.findall(r"[①②③④⑤⑥⑦⑧⑨⑩]", raw))
        nref = raw.count('epub:type="noteref"')
        aside = raw.count('epub:type="footnote"')
        if circles > 20:
            print(f"  圈码={circles:4d} noteref={nref:4d} aside={aside:4d} {r['file'][:50]}")


if __name__ == "__main__":
    main()
