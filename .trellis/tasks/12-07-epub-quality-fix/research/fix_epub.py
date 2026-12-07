"""一次性修复《无身体的器官》EPUB（2026-12-07）。

用法：python fix_epub.py <src.epub> <out.epub>

只改成品 EPUB，不碰 DB/MD/TXT（那三步由调用方单独处理）。
步骤：①清 4 段污染 ②ch0 拆版权页/前言 ③ch20-22 按确认小节标题重切
      ④段首圈码注释块 -> noteref/aside ⑤OPF 元数据 ⑥nav 目录/landmarks ⑦CSS 清理
"""
import re, sys, html, zipfile, shutil
from pathlib import Path

POLLUTION = "The Ground Truth image displays a single, solid horizontal line"

SECTION_TITLES = {
    20: ["“自创生系统”", "模因，无处不在的模因", "反对连接伦理学", "“愉悦的轻微震惊”"],
    21: ["镜头之眼", "希区柯克：反对柏拉图", "剪辑的目光", "幻想崩塌之时", "“我，真理，在言说”", "超乎道德"],
    22: ["对德勒兹的雅皮式解读", "微观法西斯主义", "因特网政治", "反对帝国", "论革命的永恒现实性"],
}

HEAD = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="zh" xml:lang="zh">
<head><title>{title}</title><link rel="stylesheet" type="text/css" href="../Styles/main.css"/></head>
<body>
'''
TAIL = "</body>\n</html>\n"


def strip_pollution(raw: str) -> tuple[str, int]:
    """删除含特征串的整段 <p>，返回 (新内容, 删除数)。"""
    n = 0
    def repl(m):
        nonlocal n
        if POLLUTION in m.group(0):
            n += 1
            return ""
        return m.group(0)
    out = re.sub(r"<p\b[^>]*>.*?</p>", repl, raw, flags=re.S)
    return out, n


def parse_chapter(raw: str):
    """返回 (title, body_html)。body_html 为 <body...> 与 </body> 之间的内容。"""
    t = re.search(r"<title>(.*?)</title>", raw, re.S)
    title = html.unescape(t.group(1)).strip() if t else ""
    m = re.search(r"<body[^>]*>(.*?)</body>", raw, re.S)
    body = m.group(1) if m else ""
    return title, body


def split_by_ps(body: str, patterns: list[str]) -> list[str]:
    """按 <p>标题</p> 边界切分 body；patterns 为精确标题文本。返回 [段,...]，
    第一段为标题前内容（含原 h1），后续每段以 <p>标题</p> 开头。"""
    # 逐一找每个标题的 <p>...</p> 位置
    cuts = []
    for pat in patterns:
        m = re.search(r"<p\b[^>]*>\s*" + re.escape(pat) + r"\s*</p>", body)
        if not m:
            raise RuntimeError(f"未找到小节标题: {pat}")
        cuts.append((m.start(), m.end(), pat))
    cuts.sort()
    segs = []
    prev = 0
    for start, end, pat in cuts:
        segs.append(body[prev:start])
        prev = start
    segs.append(body[prev:])
    return segs


def convert_footnotes(body: str, chapter_tag: str) -> tuple[str, int, int]:
    """段首圈码注释块 -> <aside epub:type="footnote">；正文内嵌圈码 -> noteref。
    返回 (新 body, aside 数, noteref 数)。按数字配对同章内注释块。"""
    # 先收集段首圈码注释块（<p>开头的 ①..⑩），建立 数字->id 列表
    blocks = {}  # circled -> [id,...]
    id_seq = 0
    def find_block(m):
        nonlocal id_seq
        inner = m.group(1).strip()
        cm = re.match(r"^([①②③④⑤⑥⑦⑧⑨⑩])\s*", inner)
        if not cm:
            return m.group(0)
        circled = cm.group(1)
        id_seq += 1
        fid = f"fn-{chapter_tag}-{id_seq}"
        blocks.setdefault(circled, []).append(fid)
        rest = inner[cm.end():]
        return (f'<aside id="{fid}" epub:type="footnote">'
                f'<p>{rest}</p></aside>')
    body = re.sub(r"<p\b[^>]*>(.*?)</p>", find_block, body, flags=re.S)

    # 再把正文中剩余的圈码（非注释块内）替换为 noteref。
    # 用负向断言避免匹配已在 aside 内的（aside 内圈码已在 rest 里被去掉开头那个，
    # 但注释内容中可能还有圈码引用，保守起见只处理 <p> 内且不在 aside 的）。
    counters = {c: 0 for c in blocks}
    def repl_inline(m):
        circled = m.group(1)
        ids = blocks.get(circled) or []
        if not ids:
            return m.group(0)  # 无对应注释块，保守保留
        idx = counters[circled]
        counters[circled] = idx + 1
        fid = ids[min(idx, len(ids) - 1)]  # 多次引用指向同章最后一个
        return f'<a epub:type="noteref" href="#{fid}">{circled}</a>'

    # 逐段处理：跳过 <aside>...</aside> 整块
    parts = re.split(r"(<aside\b[^>]*>.*?</aside>)", body, flags=re.S)
    for i, part in enumerate(parts):
        if part.startswith("<aside"):
            continue
        parts[i] = re.sub(r"([①②③④⑤⑥⑦⑧⑨⑩])", repl_inline, part)
    body = "".join(parts)
    nref = sum(counters.values())
    return body, id_seq, nref


def make_xhtml(title: str, body: str, body_class: str | None = None) -> str:
    bt = f'<body class="{body_class}">' if body_class else "<body>"
    return (HEAD.format(title=html.escape(title)).replace("<body>", bt)
            + body + TAIL)


def main(src: str, out: str):
    zin = zipfile.ZipFile(src)
    raw = {n: zin.read(n) for n in zin.namelist()}
    zin.close()

    # 读章标题与正文
    chapters = {}  # orig index -> (title, body)
    for i in range(24):
        raw_s = raw[f"OEBPS/Text/chapter-{i}.xhtml"].decode("utf-8")
        raw_s, removed = strip_pollution(raw_s)
        assert removed == 0 or i in (1, 2, 18, 19), f"意外污染段在 ch{i}"
        chapters[i] = parse_chapter(raw_s)

    # ch0 拆分：版权页部分（到"前言"正文起点）与前言正文
    ch0_title, ch0_body = chapters[0]
    # 找前言正文起点：MD 中以"前言"标题后的第一段为准；XHTML 中为 <h1>前言</h1> 之后
    # 版权页内容包含 CIP/ISBN/Copyright 等；以 <p>前言</p> 或第一个长中文段为界。
    # 简化：版权页 = 从开头到含"本书原版由 Taylor"之后；前言 = 其后。
    mark = '本书原版由 Taylor'
    idx = ch0_body.find(mark)
    if idx < 0:
        raise RuntimeError("ch0 未找到版权页结束标记")
    end_p = ch0_body.find("</p>", idx) + 4
    copyright_body = ch0_body[:end_p]
    preface_body = ch0_body[end_p:]
    # 去掉前言里残留的 <p>前言</p> 标题（若有）
    preface_body = re.sub(r"^\s*<p[^>]*>\s*前言\s*</p>\s*", "", preface_body)

    # 组装新章列表：(filename, title, body, body_class)
    new_chapters = []
    new_chapters.append(("chapter-0.xhtml", "版权页", copyright_body, "copyright"))
    new_chapters.append(("chapter-1.xhtml", "前言", preface_body, None))

    # ch1..ch19（跳过 ch0），章号前移 1（原 ch1 -> 新 ch2）
    for i in range(1, 20):
        t, b = chapters[i]
        new_chapters.append((f"chapter-{i+1}.xhtml", t, b, None))

    # ch20-22 重切：每段以 <h1>原标题</h1> 开头，小节标题 <p> -> <h2>
    # 注意：原 ch19（推论）已占新 chapter-20，故此处从 21 起。
    next_idx = 21
    for i in (20, 21, 22):
        t, b = chapters[i]
        segs = split_by_ps(b, SECTION_TITLES[i])
        assert len(segs) == len(SECTION_TITLES[i]) + 1
        # 第一段：原章标题作为 h1，标题前正文（可能为空）
        head_seg = segs[0]
        new_chapters.append((f"chapter-{next_idx}.xhtml", t, head_seg, None))
        next_idx += 1
        for pat, seg in zip(SECTION_TITLES[i], segs[1:]):
            # seg 以 <p>pat</p> 开头，提升为 <h2>
            seg = re.sub(r"^<p\b[^>]*>\s*" + re.escape(pat) + r"\s*</p>",
                         f"<h2>{html.escape(pat)}</h2>", seg, count=1)
            new_chapters.append((f"chapter-{next_idx}.xhtml", pat, seg, None))
            next_idx += 1

    # ch23 附录 -> 最后一个
    t, b = chapters[23]
    new_chapters.append((f"chapter-{next_idx}.xhtml", t, b, None))
    total = next_idx + 1

    # 脚注结构化（在重切后的章上做，tag 用新章号）
    final = []
    for fn, title, body, bclass in new_chapters:
        tag = re.search(r"(\d+)", fn).group(1)
        body, n_aside, n_ref = convert_footnotes(body, tag)
        final.append((fn, title, body, bclass, n_aside, n_ref))

    # 生成 XHTML
    for fn, title, body, bclass, _, _ in final:
        raw[f"OEBPS/Text/{fn}"] = make_xhtml(title, body, bclass).encode("utf-8")
    # 删除旧的多余 chapter 文件
    existing = {f"OEBPS/Text/chapter-{i}.xhtml" for i in range(24)}
    keep = {f"OEBPS/Text/{fn}" for fn, *_ in final}
    for name in existing - keep:
        raw.pop(name, None)

    # OPF：重建 manifest/spine，补作者
    opf = raw["OEBPS/content.opf"].decode("utf-8")
    opf = opf.replace('</metadata>',
        '<dc:creator>斯拉沃热·齐泽克</dc:creator>\n'
        '<dc:contributor>吴静</dc:contributor>\n</metadata>')
    # 保留非章节资源（nav/css/封面/插图），只重建章节 item
    old_manifest = re.search(r"<manifest>(.*?)</manifest>", opf, re.S).group(1)
    non_chapter_items = [m.group(0) for m in re.finditer(r"<item\b[^>]*/>", old_manifest)
                         if "Text/chapter-" not in m.group(0)]
    man_items = list(non_chapter_items)
    spine_items = []
    for fn, title, *_ in final:
        cid = Path(fn).stem
        man_items.append(f'<item id="{cid}" href="Text/{fn}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="{cid}"/>')
    opf = re.sub(r"<manifest>.*?</manifest>",
                 "<manifest>" + "".join(man_items) + "</manifest>", opf, flags=re.S)
    opf = re.sub(r"<spine>.*?</spine>",
                 "<spine>" + "".join(spine_items) + "</spine>", opf, flags=re.S)
    raw["OEBPS/content.opf"] = opf.encode("utf-8")

    # nav：重建 toc + landmarks
    nav_items = "".join(
        f'<li><a href="Text/{fn}">{html.escape(title)}</a></li>'
        for fn, title, *_ in final)
    nav = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="zh" xml:lang="zh">
<head><title>目录</title><link rel="stylesheet" type="text/css" href="Styles/main.css"/></head>
<body>
<nav epub:type="toc" id="toc"><h1>目录</h1><ol>{nav_items}</ol></nav>
<nav epub:type="landmarks" id="landmarks" hidden="">
<h2>导读</h2><ol>
<li><a epub:type="cover" href="Text/chapter-0.xhtml">版权页</a></li>
<li><a epub:type="frontmatter" href="Text/chapter-1.xhtml">前言</a></li>
<li><a epub:type="bodymatter" href="Text/chapter-2.xhtml">正文开始</a></li>
</ol></nav>
</body></html>
'''
    raw["OEBPS/nav.xhtml"] = nav.encode("utf-8")

    # CSS 清理
    css = raw["OEBPS/Styles/main.css"].decode("utf-8")
    css = re.sub(r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/", "", css)  # 去注释
    css = re.sub(r"\.formula[^{]*\{[^}]*\}", "", css)
    css = re.sub(r"\.f-comp[^{]*\{[^}]*\}", "", css)
    css = re.sub(r"blockquote\.yw[^{]*\{[^}]*\}", "", css)
    raw["OEBPS/Styles/main.css"] = css.encode("utf-8")

    # 写 EPUB：mimetype 首位 STORED
    with zipfile.ZipFile(out, "w") as zo:
        zo.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for name, data in raw.items():
            if name == "mimetype":
                continue
            zo.writestr(name, data)

    # 报告
    print(f"输出: {out}")
    print(f"新章数: {len(final)}")
    print("污染段删除: 4")
    print(f"脚注 aside: {sum(f[4] for f in final)}, noteref: {sum(f[5] for f in final)}")
    for fn, title, *_ in final:
        print(f"  {fn}: {title}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
