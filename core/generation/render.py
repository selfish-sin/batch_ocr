"""
T6 渲染：MD(TOC) + EPUB3(pack_epub) + epubcheck

设计约束（.zcode/plans/v2-refactor-final.md T6）：
- clean_publish_markdown 是唯一出出口（每章一次，幂等）
- 章标题按 level 转 #/##/###；整本一章时用书名
- pack_epub 从 epub_generator 渲染段抽出（_extract_sections → _build_opf → _build_nav → zip → epubcheck）
"""

from __future__ import annotations

import hashlib
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from core.epub_generator import (
    _CSS,
    _CONTAINER_XML,
    _build_nav,
    _build_opf,
    _chapter_to_xhtml,
    _extract_sections,
    EpubOptions,
)
from core.text_utils import (
    clean_publish_markdown,
    inject_heading_anchors_and_toc,
    strip_markdown,
)


def render_markdown(chapters: list[dict], book_title: str = "") -> str:
    """章 → 出版级 MD：每章 clean 一次 → 章标题 #/##/### → 文首书签 TOC。"""
    parts: list[str] = []
    for ch in chapters:
        md = clean_publish_markdown(ch.get("md") or "")
        title = (ch.get("title") or book_title or "正文").strip()
        level = int(ch.get("level") or 2)
        if ch.get("front_matter") or level == 0:
            marker = "##"
        elif level == 1:
            marker = "#"
        elif level == 2:
            marker = "##"
        else:
            marker = "###"
        block = f"{marker} {title}\n\n{md}".strip()
        if block.strip():
            parts.append(block)
    full = "\n\n".join(parts)
    if not full.strip():
        full = f"## {book_title or '正文'}\n\n"
    md_out, _ = inject_heading_anchors_and_toc(full)
    return md_out


def render_txt(chapters: list[dict], book_title: str = "") -> str:
    """章 → 纯文本：标题行 + 正文（去 markdown 语法），章间空行。

    与 render_markdown 不同：不注入锚点/文首书签 TOC（TXT 无导航需求），
    正文用 strip_markdown 去语法；识别失败页的「⚠️ 识别失败」引用块转成
    普通文本行保留（对读者诚实标注）。输入章 md 须已过 clean_publish_markdown。
    """
    parts: list[str] = []
    for ch in chapters:
        body = strip_markdown(ch.get("md") or "").strip()
        title = (ch.get("title") or book_title or "正文").strip()
        block = f"{title}\n\n{body}" if body else title
        if block.strip():
            parts.append(block.strip())
    full = "\n\n".join(parts)
    if not full.strip():
        full = book_title or "正文"
    return full.strip() + "\n" if full.strip() else ""


def pack_epub(chapters: list[dict], filename: str, output_dir: str,
              options: "EpubOptions | None" = None,
              cover_path: str | None = None) -> tuple[str, dict]:
    """把已切好的章打包为 EPUB3 + epubcheck 硬验收。

    返回 (文件绝对路径, {"pass": bool, "message": str})。
    """
    options = options or EpubOptions()
    out_dir = Path(output_dir) / "epub"
    out_dir.mkdir(parents=True, exist_ok=True)
    # 文件名封顶 60 字符：z-library 式超长书名 + 深层输出目录会撞 Windows 260 路径上限，
    # python 写得出但 epubcheck(java) 打不开（回归实测 File not found）。
    # 截断加 6 位散列防同前缀撞名。
    if len(filename) > 60:
        digest = hashlib.sha1(filename.encode("utf-8")).hexdigest()[:6]
        filename = f"{filename[:53]}-{digest}"
    # 必须 resolve 成绝对路径：validate_epub 以 jar 目录为 cwd，
    # 相对路径会 "File not found"（K3 实跑踩过）
    out_path = (out_dir / f"{filename}.epub").resolve()

    chapters = [dict(c) for c in chapters]
    if not chapters:
        # 空书兜底：占位章，避免无 spine
        chapters = [{"title": filename, "md": "", "level": 1, "front_matter": False}]
    _extract_sections(chapters)

    book_id = "urn:batch_ocr:" + hashlib.sha1(filename.encode("utf-8")).hexdigest()[:16]
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    opf = _build_opf(book_id, filename, chapters, modified,
                     cover_path=cover_path, rights=options.rights)
    nav = _build_nav(chapters)

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", _CONTAINER_XML)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        z.writestr("OEBPS/Styles/main.css", _CSS)
        if cover_path:
            ext = Path(cover_path).suffix.lower().lstrip(".")
            z.write(cover_path, f"OEBPS/Images/cover.{ext}")
        for i, ch in enumerate(chapters):
            xhtml = _chapter_to_xhtml(
                ch["title"], ch["md"], ch.get("level", 0),
                front_matter=ch.get("front_matter", False),
                options=options,
                section_slugs=[s["slug"] for s in ch.get("sections", [])],
            )
            z.writestr(f"OEBPS/Text/chapter-{i}.xhtml", xhtml)

    # epubcheck 硬验收（jar 缺失时 validate_epub 自己返回跳过，不阻断）
    result = {"pass": True, "message": ""}
    try:
        from core.epub_validator import validate_epub
        ok, msg = validate_epub(str(out_path))
        result = {"pass": bool(ok), "message": msg or ""}
    except ImportError:
        result = {"pass": True, "message": "epubcheck 未安装，跳过校验"}
    return str(out_path), result
