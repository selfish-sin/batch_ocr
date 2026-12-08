"""
T6 渲染：MD(TOC) + EPUB3(pack_epub) + epubcheck

设计约束（.zcode/plans/v2-refactor-final.md T6）：
- clean_publish_markdown 是唯一出出口（每章一次，幂等）
- 章标题按 level 转 #/##/###；整本一章时用书名
- pack_epub 从 epub_generator 渲染段抽出（_extract_sections → _build_opf → _build_nav → zip → epubcheck）
"""

from __future__ import annotations

import hashlib
import logging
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
    resolve_own_image_refs,
    strip_markdown,
)

logger = logging.getLogger(__name__)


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
              cover_path: str | None = None,
              images_dir: str | None = None, *,
              book_title: str | None = None,
              creator: str | None = None,
              contributor: str | None = None,
              publisher: str | None = None,
              date: str | None = None) -> tuple[str, dict]:
    """把已切好的章打包为 EPUB3 + epubcheck 硬验收。

    images_dir：图片资产目录（output/assets/images）。**必须显式传入**——交付是在
    临时 staging 目录里渲染的（见 OutputTarget.generate），staging 下没有 assets/，
    靠 output_dir 推出来的路径必然落空、图片会被当死链静默删光。不传则退回
    `<output_dir>/assets/images`（仅直接调用/测试用）。

    book_title：书内显示书名（dc:title / book id 之外的元数据）。缺省退回 filename；
    归一后的书名只影响元数据，**输出文件名与 book id 始终按 filename**（归属稳定）。
    creator：作者，缺省（None）从书名逗号后缀推断；显式传 "" 表示确实没有作者。
    publisher / date：版权页抽取的出版社与年份（core.generation.metadata）；
    空串/None 一律不写 dc:publisher / dc:date。

    返回 (文件绝对路径, {"pass": bool, "message": str})。
    """
    options = options or EpubOptions()
    from core.output_identity import format_dir

    out_dir = format_dir(output_dir, "epub")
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

    # ── 图片：从资产目录取文件塞进 EPUB，并把章内引用改写成 EPUB 内相对路径 ──
    # 图片名是内容哈希（云端给的），资产目录与 md 输出共用 output/assets/images/。
    # 找不到文件的引用必须**整条删掉**：EPUB 里留死链 epubcheck 直接 RSC-007 报错。
    image_dir = (images_dir if images_dir
                 else str(Path(output_dir) / "assets" / "images"))
    images: dict[str, bytes] = {}
    for ch in chapters:
        ch["md"], names = resolve_own_image_refs(
            ch.get("md") or "", image_dir, prefix="../Images/")
        for name in names:
            if name not in images:
                images[name] = (Path(image_dir) / Path(name).name).read_bytes()
    if images:
        logger.info("EPUB 内嵌图片 %d 张（%s）", len(images), filename)

    book_id = "urn:batch_ocr:" + hashlib.sha1(filename.encode("utf-8")).hexdigest()[:16]
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # 先渲染各章 XHTML，再据**实际结果**决定 manifest 的 mathml 声明：
    # 公式可能因 latex2mathml 缺失或坏 LaTeX 降级成 span.math-raw，此时章内
    # 没有 <math>，声明 properties="mathml" 会被 epubcheck 判 OPF-015。
    # 按源 md 的 $ 定界符猜会误报（MinerU 把参考文献包成 $reference_listtext...$）。
    chapter_xhtml = [
        _chapter_to_xhtml(
            ch["title"], ch["md"], ch.get("level", 0),
            front_matter=ch.get("front_matter", False),
            options=options,
            section_slugs=[s["slug"] for s in ch.get("sections", [])],
        )
        for ch in chapters
    ]
    opf = _build_opf(book_id, book_title or filename, chapters, modified,
                     cover_path=cover_path, rights=options.rights,
                     image_names=sorted(images), creator=creator,
                     contributor=contributor or None,
                     publisher=publisher or None, date=date or None,
                     mathml_flags=["<math" in x for x in chapter_xhtml])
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
        for name, blob in images.items():
            z.writestr(f"OEBPS/Images/{Path(name).name}", blob)
        for i, xhtml in enumerate(chapter_xhtml):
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
