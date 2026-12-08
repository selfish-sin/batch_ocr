"""
EPUB 生成模块
负责：EPUB3 打包（_chapter_to_xhtml + _build_opf/nav + zip + epubcheck）。

v2 起（.zcode/plans/v2-refactor-final.md T10）：分章/结构恢复已整体移入
core/generation/pipeline（六阶段 + LLM cascade + 质检门），本模块保留渲染打包段：
1. markdown 输出用 output_format='xhtml5'，<hr/>/<img/> 自闭合（html5 会留 <br> 不自闭合）
2. 每章 XHTML 用 xml.etree 校验；解析失败则降级为 html.escape 纯文本，绝不毁全书
3. mimetype 首位 + ZIP_STORE 不压缩，其余 ZIP_DEFLATED（Calibre 合规要求）
4. 内嵌 main.css：中文教材语义化样式表（字体回退链 + 标题层级 + 字段块 + 复方块 + 三段式 + 表格 + 夜间模式）
5. 输出层 clean_publish_markdown 兜底清洗（pipeline ⑥ render 已清一次，幂等）
6. 圈号 $\textcircled{N}$ 已在清洗阶段转 [^N]，xhtml 后处理补 epub:type="noteref"+footnote
7. 章节合并（_extract_sections）：章内 level-3 节标题注入 <h3 id>，供 nav 二级跳转
8. 通用化：save_epub_output/from_text/from_file 全部经 pipeline.generate，
   不依赖特定书名，适用于任何 OCR 中文教材/图书
"""

from __future__ import annotations

import hashlib
import html as _html
import logging
import re
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from html import entities as _html_entities
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape

from core.output_manager import _collect_page_blocks
from core.text_utils import (
    _MD_HEADING_RE,
    _PAGE_NOISE_RE,
    _looks_like_body_sentence,
    _normalize_title,
    clean_publish_markdown,
    heading_slug,
    hold_math_spans,
    release_math_spans,
)

logger = logging.getLogger(__name__)

_XHTML_NS = "http://www.w3.org/1999/xhtml"
# 图片扩展名 → manifest media-type（封面与正文内嵌图片共用一份，单点定义）
_IMAGE_MEDIA_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "svg": "image/svg+xml",
}


@dataclass
class EpubOptions:
    """通用化开关：控制 EPUB 生成的可选增强，默认保持教科书链路行为。

    为「任何中文材料」通用化而设，不改动已验证的中医教材/教科书链路：
    - semantic_blocks：是否标注【字段块】/方剂/三段式等教材语义块。
                       教科书/中医材料=True（默认，保持现状）；
                       小说/社科/论文/古籍等通用材料=False（避免误标方剂、病症字段）。
    - soft_headings：是否启用「软标题」识别（对无「第X章」字眼但明显是大标题的
                     居中短行/独占行补充判定为章节）。默认 False（保守，不推翻现有规则）。
    - rights：版权声明，默认 OCR 学习参考口径，可覆盖。
    """
    semantic_blocks: bool = True
    soft_headings: bool = False
    rights: str = "OCR 识别生成，仅供学习参考"
    # v2 管线：结构恢复方式（"llm" 默认走 ④；"none" 跳过 LLM 直接降级切章）
    structure: str = "llm"
    # 未提供封面图时按书名自动生成封面（core/generation/cover.py）。
    # 关掉即回到「无封面」的旧行为。
    auto_cover: bool = True


# ─── 通用语义化 CSS ───
# 面向中文 OCR 教材/图书的语义化排版样式，兼容 Kobo / 微信读书 / Apple Books
_CSS = """\
@charset "utf-8";
@namespace epub url("http://www.idpf.org/2007/ops");

/* ---------- 1. 基础 ---------- */
html { font-size: 100%; }

body {
  font-family: "Source Han Serif SC", "Noto Serif CJK SC", "Songti SC",
               "SimSun", "宋体", serif;
  line-height: 1.75;
  margin: 0 1em;
  text-align: justify;
}

p {
  margin: 0 0 0.35em 0;
  text-indent: 2em;
  orphans: 2;
  widows: 2;
}

/* ---------- 2. 标题层级 ---------- */
h1, h2, h3, h4, h5, h6 {
  font-family: "Source Han Sans SC", "Noto Sans CJK SC", "PingFang SC",
               "Microsoft YaHei", "微软雅黑", sans-serif;
  text-indent: 0;
  text-align: left;
  page-break-after: avoid;
  break-after: avoid;
  page-break-inside: avoid;
  line-height: 1.4;
}

/* 篇（上篇/中篇/下篇）分隔页 */
h1.part {
  font-size: 1.9em;
  text-align: center;
  margin: 3em 0 0.4em;
  letter-spacing: 0.3em;
  page-break-before: always;
}

/* 章 */
h1 {
  font-size: 1.5em;
  text-align: center;
  margin: 1.6em 0 1.1em;
  padding-bottom: 0.4em;
  border-bottom: 2px solid currentColor;
  page-break-before: always;
}

/* 节 */
h2 {
  font-size: 1.25em;
  margin: 1.6em 0 0.6em;
  padding-left: 0.55em;
  border-left: 4px solid currentColor;
}

/* 【块】 */
h3 {
  font-size: 1.1em;
  margin: 1.3em 0 0.45em;
}

/* 一、 */
h4 {
  font-size: 1.02em;
  margin: 1.1em 0 0.35em;
}

/* 1. 证型 */
h5 {
  font-size: 1em;
  margin: 1em 0 0.3em;
  padding: 0.12em 0.5em;
  border-left: 3px solid currentColor;
  opacity: 0.92;
}

/* （一） */
h6 {
  font-size: 0.97em;
  font-weight: normal;
  margin: 0.85em 0 0.25em;
  text-decoration: underline;
  text-underline-offset: 0.25em;
}

/* ---------- 3. 字段块 ---------- */
p.fld {
  text-indent: -1em;
  margin: 0.3em 0 0.3em 1em;
}
.fld-k {
  font-family: "Source Han Sans SC", "PingFang SC", sans-serif;
  font-weight: bold;
  margin-right: 0.15em;
}

/* ---------- 4. 复方块 ---------- */
.formula {
  margin: 0.6em 0 0.8em;
  padding: 0.5em 0.7em;
  border: 1px solid;
  border-color: rgba(128,128,128,0.35);
  border-radius: 4px;
  page-break-inside: avoid;
}
.f-name {
  text-indent: 0;
  text-align: center;
  font-weight: bold;
  font-size: 1.02em;
  margin: 0 0 0.3em;
}
.f-name cite { font-style: normal; font-weight: normal; font-size: 0.88em; opacity: 0.7; }
.f-comp {
  text-indent: 0;
  margin: 0.2em 0;
  font-size: 0.96em;
  line-height: 1.9;
  word-break: break-all;
}
.f-prep {
  text-indent: 2em;
  margin: 0.2em 0;
  font-size: 0.93em;
  font-family: "FangSong", "仿宋", "STFangsong", serif;
  opacity: 0.85;
}
.f-note { text-indent: 2em; margin: 0.25em 0 0; }

/* ---------- 5. 原文三段式 ---------- */
.classic { margin: 0.5em 0 1.2em; }
blockquote.yw {
  margin: 0.5em 0;
  padding: 0.55em 0.8em;
  border-left: 3px solid;
  border-color: rgba(128,128,128,0.5);
  background: rgba(128,128,128,0.06);
  font-family: "Source Han Serif SC", "Songti SC", "SimSun", serif;
  font-size: 1.02em;
  line-height: 1.9;
}
blockquote.yw p { text-indent: 2em; margin: 0 0 0.3em; }
blockquote.yw p:last-child { margin-bottom: 0; }
.yw-no { text-indent: 0 !important; text-align: right; font-size: 0.85em; opacity: 0.6; }
ol.zj { margin: 0.3em 0 0.6em 1.6em; padding: 0; font-size: 0.92em; line-height: 1.7; }
ol.zj li { margin: 0.15em 0; text-indent: 0; }
.sy p { text-indent: 2em; }
h4.cls-label { font-size: 0.98em; margin: 0.7em 0 0.2em; opacity: 0.8; }

/* ---------- 6. 列表 ---------- */
ul, ol { margin: 0.35em 0 0.6em 1.8em; padding: 0; }
li { margin: 0.18em 0; text-indent: 0; }
li > p { text-indent: 0; margin: 0 0 0.18em 0; }
li > p:last-child { margin-bottom: 0; }
li > p:first-child { margin-top: 0; }
li .term { font-weight: bold; margin-right: 0.4em; }

/* ---------- 7. 表格 ---------- */
table {
  width: 100%;
  table-layout: fixed;
  border-collapse: collapse;
  margin: 0.7em 0 1em;
  font-size: 0.88em;
  line-height: 1.55;
  page-break-inside: avoid;
}
caption {
  caption-side: top;
  text-align: left;
  font-weight: bold;
  font-size: 0.92em;
  padding-bottom: 0.3em;
}
th, td {
  border: 1px solid rgba(128,128,128,0.55);
  padding: 0.3em 0.45em;
  text-indent: 0;
  vertical-align: top;
  word-break: break-all;
  hyphens: none;
}
thead th {
  background: rgba(128,128,128,0.14);
  font-weight: bold;
  text-align: center;
}

/* ---------- 8. 脚注 ---------- */
a[epub|type="noteref"] {
  font-size: 0.7em;
  vertical-align: super;
  line-height: 0;
  text-decoration: none;
  padding: 0 0.1em;
}
aside[epub|type="footnote"] {
  font-size: 0.86em;
  opacity: 0.8;
  margin: 0.5em 0 0.5em 1.5em;
}
aside[epub|type="footnote"] p { text-indent: 0; margin: 0.15em 0; }

/* ---------- 9. 杂项 ---------- */
hr { border: none; border-top: 1px solid rgba(128,128,128,0.4); margin: 1.2em 0; }
.center { text-indent: 0; text-align: center; }
.noindent { text-indent: 0; }
sup, sub { line-height: 0; }
img { max-width: 100%; }
figure { margin: 0.8em 0; text-align: center; page-break-inside: avoid; }
figure img { max-width: 100%; height: auto; }
figcaption { font-size: 0.86em; opacity: 0.75; text-indent: 0; margin-top: 0.3em; }
.copyright p, .preface-sign { font-size: 0.92em; }
.preface-sign { text-align: right; text-indent: 0; margin-top: 0.8em; }
blockquote { margin: 0.6em 2em; padding-left: 0.5em; border-left: 3px solid #ccc; color: #555; }
blockquote p { text-indent: 0; }

/* ---------- 10. 夜间模式兜底 ---------- */
@media (prefers-color-scheme: dark) {
  blockquote.yw { background: rgba(255,255,255,0.05); }
  thead th { background: rgba(255,255,255,0.10); }
}

/* ---------- 11. 公式（MathML） ---------- */
math { font-family: "Latin Modern Math", "STIX Two Math", "Cambria Math", serif; }
math[display="block"] { display: block; margin: 0.75em 0; text-align: center; }
.math-raw {
  font-family: "Consolas", "Menlo", "DejaVu Sans Mono", monospace;
  font-size: 0.9em;
  word-break: break-all;
}

/* 夜间模式兜底已含于上方 @media 块 */
"""


# 后置内容关键词：索引、参考文献、附录等
_BACK_MATTER_RE = re.compile(
    r"^(?:"
    r"索引$|[^\n]*索引|参考文献|主要参考文献|"
    r"附录|附方|后记|跋$|缩略语表|"
    r"[A-Z]\s*$"  # 索引字母标头（A/B/C...单独成行）
    r")",
    re.MULTILINE,
)


def _is_back_matter(content: str) -> bool:
    """检测内容是否为后置材料（索引/参考文献/附录等）。"""
    if not content:
        return False
    head = content[:500]
    return bool(_BACK_MATTER_RE.search(head))


def _extract_sections(chapters: list[dict]) -> None:
    """给每章提取章内节标题（level 3 `### ` 行），供 nav 二级嵌套 + 锚点。

    - 扫描 md 里的 `### ` 行（_promote_structural_lines 提上来的「第X节」「一、」等）
    - 每条用 heading_slug 生成稳定 id（per-chapter 去重）
    - 存 ch["sections"] = [{"title": t, "slug": s}, ...]
    - 前置/目录章（front_matter）跳过，不展开二级（符合「前置/目录章保留一级」）
    - 章内同名节也只取首次（与 MD 管线 seen_norms 一致）

    _annotate_semantic_blocks 只加 `###### `（小标题），不加 `### `；
    _wrap_poetry 跳过 `#` 开头行——故 `### ` 行数稳定 == md 里节标题数，
    不会与 _chapter_to_xhtml 注入的 <h3> 错位。
    """
    for ch in chapters:
        if ch.get("front_matter"):
            ch["sections"] = []
            continue
        md = ch.get("md", "") or ""
        sections: list[dict] = []
        used: dict[str, int] = {}
        seen_norms: set[str] = set()
        for line in md.splitlines():
            m = _MD_HEADING_RE.match(line.strip())
            if not m or len(m.group(1)) != 3:
                continue
            title = m.group(2).strip()
            if _PAGE_NOISE_RE.match(title) or _looks_like_body_sentence(title):
                continue
            norm = _normalize_title(title)
            if norm and norm in seen_norms:
                continue
            if norm:
                seen_norms.add(norm)
            slug = heading_slug(title, used)
            sections.append({"title": title, "slug": slug})
        ch["sections"] = sections


def _degrade_to_safe(md_text: str, section_slugs: list[str] | None = None) -> str:
    """畸形内容降级：正文全转义，但保留 `### ` 节标题为 <h3 id>（供 nav 二级跳转）。

    按空行切段落包 <p>；`### ` 开头行转 <h3 id="slug"> 而不是转义成文本，
    保证降级章的 nav 二级链接仍有锚点可跳（避免死链）。
    """
    slug_iter = iter(section_slugs or [])
    parts: list[str] = []
    for para in [p.strip() for p in md_text.split("\n\n") if p.strip()]:
        lines = para.split("\n")
        for ln in lines:
            stripped = ln.strip()
            m = _MD_HEADING_RE.match(stripped)
            if m and len(m.group(1)) == 3:
                sid = next(slug_iter, "")
                if sid:
                    parts.append(f'<h3 id="{_xml_escape(sid)}">{_xml_escape(m.group(2).strip())}</h3>')
                else:
                    parts.append(f'<h3>{_xml_escape(m.group(2).strip())}</h3>')
            else:
                parts.append(f"<p>{_html.escape(ln)}</p>")
    return "".join(parts) if parts else "<p></p>"


# XML 合法名字（标签名/属性名）：OCR 噪声会造出 <s®j5inifib®...> 这种含
# 非 ASCII 符号的"标签"，直接输出会让 ET 报 invalid token，必须丢弃标签壳
_XML_NAME_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9._:-]*$")


class _XhtmlBalancer(HTMLParser):
    """把畸形 HTML 片段重建为标签平衡的 XHTML（降级前的抢救，2026-09-18）。

    背景：OCR 内容里偶有未闭合标签（如 `K<sub>n}`）、错位标签或裸噪声标签
    （`<d>` / `<Nichtgruendenköennen>`），会让 ET 校验失败。原策略是**整章
    降级为纯文本**——一个标签问题就毁掉整章的表格/加粗/列表格式（实测 28
    次）。这里用容错解析重建：自动补齐未闭合标签、丢弃找不到开标签的结束
    标签，尽量保住格式。

    只在正常校验失败后调用；重建结果还要再过一次 ET 校验，仍不过才真降级。
    """

    _VOID = frozenset((
        "br", "hr", "img", "meta", "link", "input", "area", "base",
        "col", "embed", "source", "track", "wbr",
    ))

    # EPUB3 内容模型允许的元素。OCR 数学公式里的「<It」这类噪声会被 HTML
    # 解析器当成标签；若原样重建成 <it>，XML 仍合法但 epubcheck 报 RSC-005
    # （element "it" not allowed here）。白名单外的标签一律按字面文本转义。
    _ALLOWED = frozenset("""
        a abbr address area article aside audio b bdi bdo blockquote br button
        canvas caption cite code col colgroup data datalist dd del details dfn
        div dl dt em embed fieldset figcaption figure footer form h1 h2 h3 h4
        h5 h6 header hgroup hr i iframe img input ins kbd label legend li link
        main map mark menu meta meter nav object ol optgroup option output p
        picture pre progress q rp rt ruby s samp script section select slot
        small source span strong style sub summary sup table tbody td template
        textarea tfoot th thead time tr track u ul var video wbr
        epub:switch math svg
        mi mn mo mtext mrow mfrac msqrt mroot msub msup msubsup munder mover
        munderover mtable mtr mtd mlabeledtr mstyle mspace mpadded mphantom
        mfenced menclose maction merror mstack mlongdiv msgroup msrow mscarries
        mscarry msline semantics annotation annotation-xml mmultiscripts
        mprescripts maligngroup malignmark none
    """.split())

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []
        self._stack: list[str] = []

    @staticmethod
    def _render_attrs(attrs) -> str:
        out = []
        for key, val in attrs:
            if not _XML_NAME_OK.match(key):
                continue  # 非法属性名（OCR 噪声）丢弃
            if val is None:
                # XML 不接受无值属性（<january 2003> 非法），补成 name="name"
                val = key
            safe = _xml_escape(val, {'"': "&quot;"})
            out.append(f' {key}="{safe}"')
        return "".join(out)

    def handle_starttag(self, tag, attrs):
        if not _XML_NAME_OK.match(tag):
            return  # 非法标签名：丢壳留内容
        if tag not in self._ALLOWED:
            # 非 XHTML 元素（OCR 噪声如「<It ...>」）：整体按字面文本保留，
            # 既不丢公式原文，也不产出 epubcheck 不认的元素
            raw = self.get_starttag_text() or f"<{tag}>"
            self._parts.append(_xml_escape(raw))
            return
        rendered = self._render_attrs(attrs)
        if tag in self._VOID:
            # void 元素必须自闭合：markdown 偶发输出 <br>/<hr>（HTML 风格），
            # 在 XML 里会被当成未闭合开始标签 → mismatched tag
            self._parts.append(f"<{tag}{rendered}/>")
        else:
            self._parts.append(f"<{tag}{rendered}>")
            self._stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if not _XML_NAME_OK.match(tag):
            return
        if tag not in self._ALLOWED:
            raw = self.get_starttag_text() or f"<{tag}/>"
            self._parts.append(_xml_escape(raw))
            return
        self._parts.append(f"<{tag}{self._render_attrs(attrs)}/>")

    def handle_endtag(self, tag):
        if not _XML_NAME_OK.match(tag):
            return
        if tag not in self._ALLOWED:
            self._parts.append(_xml_escape(f"</{tag}>"))
            return
        # 找不到开标签的结束标签直接丢弃；其间未闭合的标签顺带补齐
        if tag in self._stack:
            while self._stack:
                cur = self._stack.pop()
                self._parts.append(f"</{cur}>")
                if cur == tag:
                    break

    def handle_data(self, data):
        # data 里的裸 & / < / > 是非法或易错 XML 字符（OCR 数学式常见「< 11」）；
        # 实体走 handle_entityref，不会重复转义
        self._parts.append(_xml_escape(data))

    def handle_entityref(self, name):
        # 没有 DTD 时 XML 只认这 5 个预定义实体；&nbsp; 等 HTML 命名实体会
        # 让 ET 报 undefined entity，转成数字引用（未知实体直接丢弃）
        if name in _XML_PREDEFINED_ENTITIES:
            self._parts.append(f"&{name};")
            return
        ch = (_html_entities.html5.get(f"{name};")
              or _html_entities.html5.get(name))
        if ch:
            self._parts.append("".join(f"&#{ord(c)};" for c in ch))

    def handle_charref(self, name):
        self._parts.append(f"&#{name};")

    def finish(self) -> str:
        while self._stack:
            self._parts.append(f"</{self._stack.pop()}>")
        # 非法 XML 控制字符（OCR 偶发）会让 ET 报 invalid token
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", "".join(self._parts))


_XML_PREDEFINED_ENTITIES = frozenset(("amp", "lt", "gt", "quot", "apos"))


def _salvage_balanced(fragment: str) -> str | None:
    """尝试把畸形片段修复成可解析的 XHTML；失败返回 None（交给降级）。"""
    if not fragment:
        return None
    try:
        parser = _XhtmlBalancer()
        parser.feed(fragment)
        parser.close()
        fixed = parser.finish()
        ET.fromstring(
            f'<div xmlns="{_XHTML_NS}" '
            f'xmlns:epub="http://www.idpf.org/2007/ops">{fixed}</div>'
        )
        return fixed
    except Exception:
        return None


# 圈号脚注引用 [^N]（清洗阶段由 $\textcircled{N}$ 转来）
_FOOTNOTE_REF_RE = re.compile(r"\[\^(\d+)\]")
# 句末标点（抽取行内脚注定义时，到此处截断）
_FOOTNOTE_DEF_END_RE = re.compile(r"[。！？!?]")


def _extract_inline_footnotes(md: str) -> str:
    """把行内圈号注释抽成 markdown 脚注定义，放章末。

    世纪书的圈号注释是行内的：「[^1]供...注释内容。」圈号紧跟注释，
    同一行可能连续多个：「[^1]供... [^2]直...」。
    本函数把 [^N] 后到「下一个 [^M] 之前」或「句末标点」或「行末」的文本
    作为脚注定义抽出，从正文移除，以 [^N]: 定义 形式追加到章末，
    供 markdown extra 渲染。

    保守策略：宁可少抽（无内容则留 [^N] 引用，后处理降级为上标）。
    """
    if not md or "[^" not in md:
        return md

    definitions: list[str] = []
    seen: set[str] = set()

    def _extract(match: re.Match) -> str:
        num = match.group(1)
        key = f"fn{num}"
        if key in seen:
            return match.group(0)  # 已抽过，保留引用
        seen.add(key)
        rest_start = match.end()
        # 找下一个 [^M] 的位置（定义在此截断）
        next_fn = _FOOTNOTE_REF_RE.search(md, rest_start)
        # 找句末标点位置
        end_m = _FOOTNOTE_DEF_END_RE.search(md, rest_start)
        # 取两者中较早的作为定义结尾
        cut = len(md)
        if next_fn and end_m:
            cut = min(next_fn.start(), end_m.end())
        elif next_fn:
            cut = next_fn.start()
        elif end_m:
            cut = end_m.end()
        else:
            # 到行末
            nl = md.find("\n", rest_start)
            cut = nl if nl > 0 else len(md)
        note_text = md[rest_start:cut].strip()
        # 去掉定义尾巴可能带的句末标点（已含在 cut 里时）
        note_text = note_text.rstrip("。！？!? \t")
        if note_text and len(note_text) <= 120:  # 保守：太长不像注释，不抽
            definitions.append(f"[^{num}]: {note_text}")
            return match.group(0)  # 保留引用标记，定义在章末
        return match.group(0)  # 抽不出，留引用待后处理降级

    new_md = _FOOTNOTE_REF_RE.sub(_extract, md)
    if definitions:
        new_md = new_md.rstrip() + "\n\n" + "\n".join(definitions) + "\n"
    return new_md


def _postprocess_footnotes_xhtml(body_html: str) -> str:
    """xhtml 后处理：给 markdown extra 渲染的脚注加 epub:type。

    markdown extra 把 [^N] 渲染成 <sup><a class="footnote-ref" href="#fn:N">...</a></sup>，
    把 [^N]: 定义渲染成 <div class="footnote">...<hr/>...</div>。
    本函数：
    - <a class="footnote-ref"> → 加 epub:type="noteref"
    - <div class="footnote"> → <aside epub:type="footnote">
    - 无定义的 [^N] 字面残留 → 降级为 <sup>N</sup>
    """
    # 脚注引用加 epub:type
    body_html = re.sub(
        r'(<a\s+class="footnote-ref")',
        r'\1 epub:type="noteref"',
        body_html,
    )
    # 脚注定义 <div class="footnote">...</div> → <aside epub:type="footnote">...</aside>
    # markdown extra 生成：<div class="footnote"><hr/><ol>...</ol></div>
    # 整体替换开闭标签，避免 mismatched tag
    body_html = re.sub(
        r'<div\s+class="footnote">(.*?)</div>',
        r'<aside epub:type="footnote">\1</aside>',
        body_html,
        flags=re.S,
    )
    # 无定义残留的 [^N] 字面 → 上标 <sup>N</sup>
    body_html = _FOOTNOTE_REF_RE.sub(r"<sup>\1</sup>", body_html)
    return body_html


def _wrap_poetry(md: str) -> str:
    """连续短行（≥3 行，每行≤20 字，无句号结尾）包成 blockquote，避免每行被缩进。

    诗歌/引文特征：多行短句、不以句末标点收尾。markdown 渲染会把每行当独立 <p>，
    被 text-indent:2em 缩进，观感差。包进 blockquote 统一去缩进。

    实现按空行分段：每段内若全部为「短行 + 无句末标点 + 非结构行」且行数≥3，
    则整段包成 blockquote；否则原样保留。
    """
    if not md:
        return md
    paragraphs = re.split(r"\n\n+", md)
    out: list[str] = []
    for para in paragraphs:
        lines = [ln for ln in para.split("\n") if ln.strip()]
        if (len(lines) >= 3
                and all(
                    not ln.strip().startswith(("#", ">", "-"))
                    and len(ln.strip()) <= 20
                    and not re.search(r"[。！？!?]$", ln.strip())
                    for ln in lines
                )):
            out.append("\n".join(f"> {ln.strip()}" for ln in lines))
        else:
            out.append(para)
    return "\n\n".join(out)


def _annotate_semantic_blocks(md: str, enabled: bool = True) -> str:
    """识别中文教材语义块并添加标记。

    处理模式：
    - 【字段块】如【证候】【病机】【治法】【临床表现】等 → p.fld+.fld-k
    - 复方/方剂名后跟药物组成行 → .formula 块
    - 【原文】【注解】【释义】三段式 → blockquote.yw / ol.zj / .sy
    - 表X-X 表标题 → <caption>
    - （一）（二）小标题 → h6

    enabled=False 时原样返回（通用材料不标注教材语义块）。
    """
    if not md or not enabled:
        return md

    lines = md.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # 【字段块】行：以【...】开头的行，字段值在同行或后续行
        # 匹配模式：【证候】发热... 或 【证候】\n 发热...
        field_m = re.match(r'^(【[^】]+】)(.*)$', stripped)
        if field_m and not stripped.startswith('#'):
            label = field_m.group(1)
            rest = field_m.group(2).strip()
            # 确保字段块之间有空行分隔（markdown 否则会合并为同段）
            if out and out[-1].strip() and out[-1].strip() != '---':
                out.append('')  # 插入空行分隔
            if rest:
                out.append(f'**{label}** {rest}')
            else:
                out.append(f'**{label}**')
            i += 1
            continue

        # 表X-X / 表X / 附表X 表标题行 → 保留，后处理转 caption
        if re.match(r'^(?:附)?表[\d一二三四五六七八九十百]+[-－•·]?[\d一二三四五六七八九十百]*', stripped) and len(stripped) < 60:
            out.append(f'**{stripped}**')
            i += 1
            continue

        # （一）（二）小标题 → h6
        if re.match(r'^[（(][一二三四五六七八九十百]+[)）]', stripped) and len(stripped) < 50:
            out.append(f'###### {stripped}')
            i += 1
            continue

        out.append(line)
        i += 1

    return "\n".join(out)


def _postprocess_semantic_xhtml(body_html: str) -> str:
    """xhtml 后处理：把 markdown 渲染的加粗模式转为语义 class。

    - <strong>【字段名】</strong> → 拆成 <p class="fld"><b class="fld-k">【字段名】</b>...</p>
    - <strong>表X-X ...</strong> 后接 <table> → 转为 <caption>
    - <h6> 保留（CSS 已有样式）
    """
    # 字段块：<p><strong>【证候】</strong> 文本</p> → <p class="fld"><b class="fld-k">【证候】</b> 文本</p>
    body_html = re.sub(
        r'<p><strong>(【[^】]+】)</strong>\s*(.*?)</p>',
        r'<p class="fld"><b class="fld-k">\1</b>\2</p>',
        body_html,
    )
    # 纯标签字段块：<p><strong>【证候】</strong></p> → <p class="fld"><b class="fld-k">【证候】</b></p>
    body_html = re.sub(
        r'<p><strong>(【[^】]+】)</strong></p>',
        r'<p class="fld"><b class="fld-k">\1</b></p>',
        body_html,
    )
    # 表格标题 → caption：<p><strong>表X-X ...</strong></p>\n<table> → <table><caption>...</caption>
    body_html = re.sub(
        r'<p><strong>((?:附)?表[\d一二三四五六七八九十百]+[-－•·]?[\d一二三四五六七八九十百]*[^<]*)</strong></p>\s*(<table)',
        r'\2><caption>\1</caption',
        body_html,
    )
    # 表格第一行转为 thead/th（如果是 <tr><td>...</td></tr> 模式）
    # 只处理第一个 <tr>，如果全是 <td> 则转为 <tr><th>
    def _table_thead(m: re.Match) -> str:
        table_content = m.group(1)
        # caption 必须是 <table> 的第一个子元素：先剥离，行结构处理完再放回最前。
        # 不剥离会被下面的 tbody 包裹 → 非法 XHTML（epubcheck RSC-005），
        # 且原实现把转好的 thead 又 replace 删掉 → 表头行静默丢失（温病学 8-10 实测）。
        caption_m = re.match(r'^(<caption>.*?</caption>)\s*', table_content, re.S)
        caption = caption_m.group(1) if caption_m else ''
        if caption:
            table_content = table_content[caption_m.end():].lstrip()
        # markdown 的 tables 扩展（xhtml5）**已经**产出规范 <thead>/<tbody>。
        # 再包一层 tbody 会得到 `<table><tbody><thead>…</thead><tbody>…`，
        # thead 落在 tbody 里 → epubcheck RSC-005（27学霸笔记—中医内科学实测
        # 288 条错误）。已有表结构就只把 caption 归位，其余原样透传。
        if '<thead>' in table_content or '<tbody>' in table_content:
            return f'<table>{caption}{table_content}</table>'
        # 拆分 tr
        trs = re.findall(r'<tr>(.*?)</tr>', table_content, re.S)
        thead = ''
        body_rows = table_content
        if len(trs) >= 2:
            first_tr = trs[0]
            # 如果第一行全是 <td>，转为 <th>
            if '<td>' in first_tr and '<th>' not in first_tr:
                first_tr_th = re.sub(r'<td>', '<th>', first_tr)
                first_tr_th = re.sub(r'</td>', '</th>', first_tr_th)
                thead = f'<thead><tr>{first_tr_th}</tr></thead>'
                old_first = f'<tr>{trs[0]}</tr>'
                body_rows = table_content.replace(old_first, '', 1).lstrip()
        if body_rows.strip():
            body_rows = f'<tbody>{body_rows}</tbody>'
        return f'<table>{caption}{thead}{body_rows}</table>'

    body_html = re.sub(r'<table>(.*?)</table>', _table_thead, body_html, flags=re.S)
    # def_list 在「术语行是标题/非段落」时会产出 <dl><dd>（缺 dt）。
    # HTML5 容忍，EPUB3 结构要求 dl 以 dt 开头，epubcheck 报 RSC-005；
    # 补一个空 dt 保结构（正文内容不动）。
    body_html = re.sub(r"<dl>\s*<dd>", "<dl><dt></dt><dd>", body_html)
    return body_html


_MD_EXTENSIONS = ["abbr", "def_list", "fenced_code", "footnotes",
                  "md_in_html", "tables", "sane_lists"]

# latex2mathml 缺失时整库公式都会降级，只提示一次（由 _math_to_mathml 置 True）
_MATHML_IMPORT_WARNED = False


def _strip_mathop(tex: str) -> str:
    """`\\mathop{X}\\limits` → `X`，并去掉孤立的 `\\limits`。

    latex2mathml 3.81 把 `\\mathop{…}` 渲染成 `<mo><mrow>…</mrow></mo>`（`mo`
    不许含子元素）外加一个**空** `<munderover/>`（要求 3 个子元素），两条都违反
    MathML 内容模型 → epubcheck RSC-005（2026-12-01《控制工程数学基础》p120
    `H(s)=\\mathop{\\longleftrightarrow}\\limits h(t)` 实测）。`\\mathop`/`\\limits`
    只是排版修饰，去掉后语义不变、输出合法。
    """
    out = []
    i = 0
    n = len(tex)
    while True:
        j = tex.find("\\mathop", i)
        if j < 0:
            out.append(tex[i:])
            break
        out.append(tex[i:j])
        k = j + len("\\mathop")
        while k < n and tex[k] in " \t\n":
            k += 1
        if k >= n or tex[k] != "{":
            # 不是 \mathop{…}（如 \mathop 裸用）：原样保留，交给后续兜底
            out.append(tex[j:k])
            i = k
            continue
        depth = 0
        m = k
        while m < n:
            if tex[m] == "{":
                depth += 1
            elif tex[m] == "}":
                depth -= 1
                if depth == 0:
                    break
            m += 1
        if m >= n:          # 括号不配对：不猜，整段保留
            out.append(tex[j:])
            break
        out.append(tex[k + 1:m])
        i = m + 1
    return "".join(out).replace("\\limits", "")


def _repair_mathml_children(out: str) -> str:
    """修 latex2mathml 产出的两类非法结构，否则 epubcheck 报 RSC-005。

    ① 子元素**过多**：`\\pmod` 这类命令会吐出 `<msup><mspace/><mi>mod</mi>…`，
       `msup/msub/munder/mover` 只许 2 个、`msubsup/munderover` 只许 3 个、
       `mfrac/mroot` 只许 2 个 → 降成 `mrow`（任意子元素，保内容）。
    ② 子元素**过少**：`\\mathop{…}\\limits` 会留下空的 `<munderover/>`，
       同样非法 → 也降成 `mrow`。
    ③ `mo` 含子元素（latex2mathml 给 `\\mathop` 包了 `<mo><mrow>…`）→ 降成 `mrow`。
    """
    ns = "http://www.w3.org/1998/Math/MathML"
    ET.register_namespace("", ns)
    root = ET.fromstring(out)
    fixed = False
    for el in root.iter():
        if not isinstance(el.tag, str) or not el.tag.startswith(f"{{{ns}}}"):
            continue
        name = el.tag.split("}", 1)[1]
        limit = {"msup": 2, "msub": 2, "munder": 2, "mover": 2,
                 "msubsup": 3, "munderover": 3, "mfrac": 2, "mroot": 2}
        if name in limit and len(el) != limit[name]:
            el.tag = f"{{{ns}}}mrow"
            fixed = True
        elif name == "mo" and len(el):
            el.tag = f"{{{ns}}}mrow"
            fixed = True
    return ET.tostring(root, encoding="unicode") if fixed else out


def _math_to_mathml(span: str) -> str:
    """`$..$` / `$$..$$` → MathML 片段；转不了就降级成原文文本（不丢内容）。

    EPUB3 原生支持 MathML，阅读器不需要 JS。实测（泛函分析/解析数论史 3761 条）
    转换成功率 99.7%，失败几乎全是 `\\left\\{…` 少了收尾的 `\\right.`——补上再试一次。
    """
    global _MATHML_IMPORT_WARNED
    display = span.startswith("$$")
    latex = span[2:-2] if display else span[1:-1]
    # OCR 把 JSON 的 \uXXXX 转义带进公式时，latex2mathml 会把 \u 当命令，
    # 产出乱码 MathML（2026-12-08《胡塞尔 第4卷》147 个乱码 math）。
    # 进入转换前先还原成真实字符；还原不了的保持原样交给降级分支。
    from core.text_utils import decode_u_escapes
    latex = decode_u_escapes(latex)
    tex = latex.strip()
    missing = tex.count("\\left") - tex.count("\\right")
    if missing > 0:
        tex = tex + " \\right." * missing
    tex = _strip_mathop(tex)
    try:
        import latex2mathml.converter as _conv
    except ImportError:
        # 整库降级（不是单条公式失败）：只提醒一次，否则几千条公式刷屏 debug
        if not _MATHML_IMPORT_WARNED:
            _MATHML_IMPORT_WARNED = True
            logger.warning(
                "缺少 latex2mathml，全部公式降级为原文（pip install latex2mathml）")
        return f'<span class="math-raw">{_xml_escape(latex)}</span>'
    try:
        out = _conv.convert(tex, display="block" if display else "inline")
        # latex2mathml 3.81 会把 `\&` 原样吐成 <mi>&</mi>（未转义），XML 直接
        # 非法 → 整章 ET 校验失败（实测 1080 高观点下的初等数学 178010 条 RSC-005）。
        # 这里只补未成实体的裸 `&`。
        out = re.sub(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)",
                     "&amp;", out)
        return _repair_mathml_children(out)
    except Exception:
        logger.debug("公式转 MathML 失败，降级为原文: %s", latex[:80])
        return f'<span class="math-raw">{_xml_escape(latex)}</span>'


def _md_to_xhtml5(md: str) -> str:
    """markdown → xhtml5 片段。

    极深的列表嵌套会让 markdown 的块解析递归触顶（RecursionError，实测
    马尔库塞文集「书签」章），此时临时抬高递归上限重试一次——正常内容
    不会走到这个分支。
    """
    import markdown

    try:
        return markdown.markdown(md, output_format="xhtml5",
                                 extensions=_MD_EXTENSIONS)
    except RecursionError:
        old = sys.getrecursionlimit()
        sys.setrecursionlimit(max(old, 20000))
        try:
            return markdown.markdown(md, output_format="xhtml5",
                                     extensions=_MD_EXTENSIONS)
        finally:
            sys.setrecursionlimit(old)


def _chapter_to_xhtml(title: str | None, md: str, level: int = 0,
                      front_matter: bool = False,
                      options: "EpubOptions | None" = None,
                      section_slugs: list[str] | None = None) -> str:
    """单章 markdown → 完整 XHTML 文档（含风险3的校验+降级）。

    title 非 None 时在 body 开头插 <h1>（level<=2）；
    md 转 xhtml5 片段，经语义后处理补 class/epub:type。
    options.semantic_blocks=False 时跳过教材语义块标注（通用材料）。
    section_slugs：章内 <h3> 的锚点 id 列表（来自 _extract_sections），
                  按序注入，供 nav 二级链接跳转。长度应 == md 里 ### 行数。
    """
    try:
        import markdown  # 局部导入，避免无 epub 需求时强依赖
    except ImportError:
        raise RuntimeError(
            "缺少 markdown 包（EPUB 渲染依赖）。请运行: "
            "venv\\Scripts\\python -m pip install markdown"
        ) from None

    # 章标题：level 1/2 → h1（level==1 是篇/章级，level==2 是章级）
    if title:
        heading_tag = "h1"
        title_html = f"<{heading_tag}>{_xml_escape(title)}</{heading_tag}>\n"
    else:
        title_html = ""

    # 诗歌/短行包 blockquote
    md = _wrap_poetry(md)
    # 语义块标注（通用材料可关闭）
    md = _annotate_semantic_blocks(md, enabled=bool(options is None or options.semantic_blocks))
    # 圈号脚注：抽行内注释为定义
    md = _extract_inline_footnotes(md)
    # 公式必须**在 markdown 之前**隔离：python-markdown 会吃掉 `\{` `\_` 的反斜杠、
    # 把 `_` 当强调，直接拿 `$..$` 去转会把 LaTeX 拆坏。
    md, _math_spans = hold_math_spans(md)

    body_fragment = ""
    try:
        body_fragment = _md_to_xhtml5(md)
        # 语义后处理：加粗字段 → p.fld，表标题 → caption，表格 → thead/th
        body_fragment = _postprocess_semantic_xhtml(body_fragment)
        # 圈号脚注后处理：epub:type
        body_fragment = _postprocess_footnotes_xhtml(body_fragment)
        # 占位符 → MathML（转不了的降级为 span.math-raw 原文）
        body_fragment = release_math_spans(
            body_fragment, [_math_to_mathml(s) for s in _math_spans])
        # 节锚点：按序给 <h3> 注入 id（供 nav 二级链接跳转）
        if section_slugs:
            it = iter(section_slugs)
            def _inject_h3_id(m: re.Match) -> str:
                sid = next(it, "")
                return f'<h3 id="{_xml_escape(sid)}">' if sid else m.group(0)
            body_fragment = re.sub(r'<h3>', _inject_h3_id, body_fragment)
        # 风险3：校验整章能被 XML 解析
        ET.fromstring(
            f'<div xmlns="{_XHTML_NS}" '
            f'xmlns:epub="http://www.idpf.org/2007/ops">'
            f'{title_html}{body_fragment}</div>'
        )
        body_html = title_html + body_fragment
    except Exception as e:
        # 抢救：先把畸形片段重建为标签平衡的 XHTML（常见成因是 OCR 留下的
        # 未闭合/错位标签），能救回就保住表格/加粗/列表格式；救不回才整章降级。
        salvaged = _salvage_balanced(body_fragment)
        if salvaged is not None:
            logger.info("EPUB 章节 XHTML 标签已修复（未降级）: %s", e)
            body_html = title_html + salvaged
        else:
            # 降级：标题保留 + 正文全转义（但保留节标题为 <h3 id>，供 nav 二级跳转）
            logger.warning("EPUB 章节 XHTML 校验失败，降级为纯文本: %s", e)
            # md 里仍是占位符，降级前先还原成 $..$ 原文，否则正文全是 U+E000
            body_html = title_html + _degrade_to_safe(
                release_math_spans(md, _math_spans), section_slugs)

    # 编码安全：确保 title 是合法 UTF-8（杜绝 GBK 残留）
    head_title = title or "正文"
    # 强制 UTF-8 编码（如果 title 含 GBK 残留字节，替换为问号）
    try:
        head_title.encode('utf-8').decode('utf-8')
    except (UnicodeDecodeError, UnicodeEncodeError):
        head_title = head_title.encode('utf-8', errors='replace').decode('utf-8', errors='replace')
    esc_title = _xml_escape(head_title)

    # 前置内容加 class
    body_class = ' class="copyright"' if front_matter else ''
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="{_XHTML_NS}" xmlns:epub="http://www.idpf.org/2007/ops" '
        f'lang="zh" xml:lang="zh">\n'
        f"<head><title>{esc_title}</title>"
        '<link rel="stylesheet" type="text/css" href="../Styles/main.css"/>'
        "</head>\n"
        f"<body{body_class}>\n{body_html}\n</body>\n"
        "</html>\n"
    )


def split_title_author(title: str) -> tuple[str, str]:
    """拆书名/作者：文件名常是「书名,作者」或「书名（第X版）人卫十四五 作者」。

    作者口径沿用旧行为——只认最后一个逗号后的短片段（≤20 字），
    其余情况整串当书名。EPUB 元数据与自动封面共用这一份判断。
    """
    if "," in title:
        head, tail = title.rsplit(",", 1)
        if len(tail.strip()) <= 20 and tail.strip():
            return head.strip(), tail.strip()
    return title, ""


def _md_has_math(md: str) -> bool:
    """md 里是否存在公式定界符（`$..$` / `$$..$$`）。"""
    return bool(_MATH_DELIM_RE.search(md))


_MATH_DELIM_RE = re.compile(r"\$\$.+?\$\$|\$[^$\n]+?\$", re.S)


def _build_opf(book_id: str, title: str, chapters: list[dict],
               modified: str, cover_path: str | None = None,
               rights: str = "OCR 识别生成，仅供学习参考",
               image_names: list[str] | None = None,
               creator: str | None = None,
               contributor: str | None = None,
               publisher: str | None = None,
               date: str | None = None,
               mathml_flags: list[bool] | None = None) -> str:
    """content.opf (纯 EPUB3)：manifest 含 nav + css + 各章（+ 图片），spine 含全部章。

    EPUB3 必填：version=3.0、dcterms:modified、nav(properties=nav)。
    全部章进 spine。
    cover_path：可选封面图（自动识别扩展名写 manifest + cover meta）。
    image_names：正文内嵌图片（OEBPS/Images/ 下的文件名）——**必须逐个进 manifest**，
                 否则 epubcheck 报 RSC-008（未被 manifest 引用的资源）/RSC-007（引用不存在的资源）。
    rights：版权声明，可配（通用材料覆盖默认 OCR 口径）。
    creator：作者；None 表示「从书名逗号后缀推断」，显式 "" 表示确实没有作者
             （书名已被归一成不含作者的干净书名时必须显式传）。
    mathml_flags：每章 XHTML 是否真的含 `<math>`（与 chapters 同序）。pack_epub
             传实际渲染结果；None 时退回按 md 的 `$` 定界符猜（仅直接调用的旧路径）。
             OPF-015：声明 properties="mathml" 但章内没有 MathML 会判错，所以不能
             只看源 md——公式可能因 latex2mathml 缺失/坏 LaTeX 降级成 span.math-raw。
    """
    manifest_items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="css" href="Styles/main.css" media-type="text/css"/>',
    ]
    # 封面图（若有）：manifest + meta，阅读器首屏可见
    if cover_path:
        ext = Path(cover_path).suffix.lower().lstrip(".")
        cover_mt = _IMAGE_MEDIA_TYPES.get(ext, "image/jpeg")
        manifest_items.append(
            f'<item id="cover" href="Images/cover.{ext}" '
            f'media-type="{cover_mt}" properties="cover-image"/>'
        )
    for i, name in enumerate(image_names or []):
        fname = Path(name).name
        ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else "jpg"
        manifest_items.append(
            f'<item id="img-{i}" href="Images/{fname}" '
            f'media-type="{_IMAGE_MEDIA_TYPES.get(ext, "image/jpeg")}"/>'
        )
    for i, ch in enumerate(chapters):
        # 含公式的章必须在 manifest 声明 properties="mathml"，否则 epubcheck
        # 报 OPF-014；但声明了却没有 <math> 会报 OPF-015——必须以实际生成的
        # XHTML 为准（pack_epub 传 mathml_flags）。
        if mathml_flags is not None and i < len(mathml_flags):
            has_math = mathml_flags[i]
        else:
            has_math = _md_has_math(ch.get("md") or "")
        props = ' properties="mathml"' if has_math else ""
        manifest_items.append(
            f'<item id="chap-{i}" href="Text/chapter-{i}.xhtml" '
            f'media-type="application/xhtml+xml"{props}/>'
        )
    # spine：全部章（nav 引用必须指向 spine item，否则 epubcheck 报 RSC-011）
    spine_items = "".join(
        f'<itemref idref="chap-{i}"/>' for i in range(len(chapters))
    )

    # 书名列里通常夹带作者（「书名（第X版）人卫十四五 作者1,作者2」）：
    # 拆法与自动封面共用 split_title_author 一份判断。
    # creator 显式传入（含 ""）时以调用方为准——书名已被 title 模块归一、
    # 不再带作者后缀，此时不能再从书名里猜。
    clean_title, derived_creator = split_title_author(title)
    if creator is None:
        creator = derived_creator
    creator = creator.strip()

    meta_extra = ""
    if creator:
        meta_extra = f'<dc:creator>{_xml_escape(creator)}</dc:creator>\n'
    if contributor:
        meta_extra += f'<dc:contributor>{_xml_escape(contributor)}</dc:contributor>\n'
    # 出版社 / 年份来自版权页抽取（core.generation.metadata），抽不到就不写，
    # 不用「未知」占位——阅读器书库里一屏「未知出版社」比空更难用。
    if publisher:
        meta_extra += f'<dc:publisher>{_xml_escape(publisher)}</dc:publisher>\n'
    if date:
        meta_extra += f'<dc:date>{_xml_escape(date)}</dc:date>\n'
    meta_extra += f'<dc:rights>{_xml_escape(rights)}</dc:rights>\n'
    if cover_path:
        meta_extra += '<meta name="cover" content="cover"/>\n'

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" '
        'version="3.0" xml:lang="zh">\n'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'<dc:identifier id="bookid">{_xml_escape(book_id)}</dc:identifier>\n'
        f'<dc:title>{_xml_escape(clean_title)}</dc:title>\n'
        '<dc:language>zh-CN</dc:language>\n'
        f'{meta_extra}'
        f'<meta property="dcterms:modified">{modified}</meta>\n'
        "</metadata>\n"
        f"<manifest>\n{''.join(manifest_items)}\n</manifest>\n"
        f"<spine>\n{spine_items}</spine>\n"
        "</package>\n"
    )


def _build_nav(chapters: list[dict]) -> str:
    """nav.xhtml (EPUB3 必填导航文档)：toc nav（章 > 节 二级嵌套）+ landmarks。

    - 章为一级条目；章内节标题（ch["sections"]，来自 md 里 `### ` 行）作为
      二级嵌套 <ol> 挂在章 <li> 下，链接到章内 <h3 id="slug"> 锚点
    - 前置/目录章（front_matter）不展开二级，保留为一级条目
    - 编码安全：确保标题是合法 UTF-8
    - 前置内容标记为 frontmatter landmark
    """
    entries: list[str] = []
    front_matter_idx = -1
    body_start_idx = -1

    for i, ch in enumerate(chapters):
        title = ch["title"] or ("前言" if i == 0 else f"第 {i} 节")

        # 编码安全：确保 UTF-8
        try:
            title = title.encode('utf-8').decode('utf-8')
        except (UnicodeDecodeError, UnicodeEncodeError):
            title = title.encode('utf-8', errors='replace').decode('utf-8', errors='replace')

        esc = _xml_escape(title)
        href = f'<a href="Text/chapter-{i}.xhtml">{esc}</a>'

        if ch.get("front_matter") and front_matter_idx < 0:
            front_matter_idx = i
        elif not ch.get("front_matter") and front_matter_idx >= 0 and body_start_idx < 0:
            body_start_idx = i

        sections = ch.get("sections") or []
        if sections and not ch.get("front_matter"):
            sub_items = "".join(
                f'<li><a href="Text/chapter-{i}.xhtml#{_xml_escape(s["slug"])}">'
                f'{_xml_escape(s["title"])}</a></li>'
                for s in sections
            )
            entries.append(f'<li>{href}<ol>{sub_items}</ol></li>')
        else:
            entries.append(f'<li>{href}</li>')

    toc_items = "<ol>" + "".join(entries) + "</ol>"

    # landmarks
    landmarks = []
    if front_matter_idx >= 0:
        landmarks.append(
            f'<li><a epub:type="frontmatter" href="Text/chapter-{front_matter_idx}.xhtml">封面</a></li>'
        )
    body_idx = body_start_idx if body_start_idx >= 0 else 0
    landmarks.append(
        f'<li><a epub:type="bodymatter" href="Text/chapter-{body_idx}.xhtml">正文开始</a></li>'
    )
    landmarks_xml = "\n".join(landmarks)

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh" xml:lang="zh">\n'
        '<head><title>目录</title>'
        '<link rel="stylesheet" type="text/css" href="Styles/main.css"/>'
        '</head>\n'
        '<body>\n'
        '<nav epub:type="toc" id="toc">\n'
        '<h1>目录</h1>\n'
        f'{toc_items}\n'
        '</nav>\n'
        '<nav epub:type="landmarks" id="landmarks" hidden="">\n'
        '<h2>导读</h2>\n'
        '<ol>\n'
        f'{landmarks_xml}\n'
        '</ol>\n'
        '</nav>\n'
        '</body>\n'
        '</html>\n'
    )


_CONTAINER_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
    '<rootfiles>\n'
    '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
    "</rootfiles>\n"
    "</container>\n"
)


def save_epub_output(output_dir: str, filename: str, pages: list,
                     options: "EpubOptions | None" = None,
                     cover_path: str | None = None) -> str:
    """生成 EPUB 电子书。输出 output/books/epub/{filename}.epub。

    v2 起（.zcode/plans/v2-refactor-final.md T10）：保留旧签名，内部改走
    core.generation.pipeline（结构恢复 + 锚点切章 + 硬交付线），GUI 零改动。

    Args:
        output_dir: 输出根目录
        filename: 文件名（不含扩展名，用作书名）
        pages: 数据库页面记录列表，或已规整的 page_blocks
               [{page_num, content, is_error}, ...]
        options: EpubOptions 通用化开关（语义块/软标题/rights/structure）
        cover_path: 可选封面图路径
    Returns:
        epub 文件绝对路径
    Raises:
        RuntimeError: 无可用页面时
    """
    if not pages:
        raise RuntimeError("无可用页面，无法生成 EPUB")
    # 延迟导入避免环：pipeline ① collect 复用 output_manager._collect_page_blocks
    from core.generation.pipeline import GenerateOptions, generate

    result = generate(output_dir, filename, pages, GenerateOptions(
        epub=True, epub_options=options or EpubOptions(), cover_path=cover_path))
    epub_path = result.get("epub")
    if not epub_path:
        raise RuntimeError("v2 管线未能生成 EPUB")
    return epub_path


def _texts_to_page_blocks(texts: list[str]) -> list[dict]:
    """把纯文本块列表规整为 page_blocks（供 save_epub_from_text 复用下游）。

    每元素视为一「页」：空元素跳过（不占位），其余作为 content。
    engine 标 "glm"：v2 无 LLM 层时的兜底按 ## 标题切章——
    用户自备 Markdown 材料的 #/## 标题因此仍能切章（软标题规则已删）。
    """
    blocks: list[dict] = []
    for i, t in enumerate(texts):
        content = (t or "").strip()
        if not content:
            continue
        blocks.append({"page_num": i + 1, "content": content, "is_error": False,
                       "engine": "glm"})
    return blocks


def save_epub_from_text(output_dir: str, filename: str, texts: list[str],
                        options: "EpubOptions | None" = None,
                        cover_path: str | None = None) -> str:
    """通用入口：任意中文文本块 → EPUB（不依赖 OCR 数据库）。

    适用于：纯文本 / Markdown / 已复制的可复制件 / 现成文字材料等。
    直接复用 save_epub_output 的全部下游逻辑（分章/目录/品注/降级/验收）。

    Args:
        output_dir: 输出根目录
        filename: 书名（不含扩展名）
        texts: 文本块列表，每元素=一页/一个文本片段
        options: EpubOptions 开关；通用材料建议 semantic_blocks=False
        cover_path: 可选封面图
    """
    blocks = _texts_to_page_blocks(texts)
    return save_epub_output(output_dir, filename, blocks,
                            options=options, cover_path=cover_path)


_COVER_CANDIDATES = ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
                     "封面.jpg", "封面.png", "封面.jpeg")


def _find_cover(base_dir: str | Path) -> str | None:
    """在输入目录自动探测封面图（cover.* / 封面.*），找到返回路径。"""
    d = Path(base_dir)
    if not d.is_dir():
        return None
    for name in _COVER_CANDIDATES:
        p = d / name
        if p.is_file():
            return str(p)
    return None


def save_epub_from_file(output_dir: str, filename: str, file_path: str | Path,
                        options: "EpubOptions | None" = None,
                        cover_path: str | None = None) -> str:
    """通用入口：从文本文件 → EPUB（不依赖 OCR 数据库）。

    支持 .txt / .md（按空行分段，每段视为一「页」喂给下游分章逻辑）。
    自动探测同目录封面图（cover.*/封面.*）。通用材料默认 sematic_blocks=False。

    Args:
        output_dir: 输出根目录
        filename: 书名（不含扩展名）
        file_path: 文本文件路径（.txt/.md）
        options: EpubOptions 开关；不传则通用默认（语义块关）
        cover_path: 可选封面图，覆盖自动探测
    """
    fp = Path(file_path)
    if not fp.is_file():
        raise RuntimeError(f"输入文件不存在：{file_path}")
    text = fp.read_text(encoding="utf-8", errors="replace")
    # 按空行分段，每段作为一「页」；保留段落内换行
    segments = [s.strip() for s in re.split(r"\n\s*\n", text) if s.strip()]
    # 通用材料默认关闭教材语义块标注（避免误标方剂/字段块）
    opts = options if options is not None else EpubOptions(semantic_blocks=False)
    cover = cover_path or _find_cover(fp.parent)
    return save_epub_from_text(output_dir, filename, segments,
                               options=opts, cover_path=cover)
