"""
EPUB 生成模块
负责：把 OCR 页面产出为 EPUB3 电子书（分章 + nav 目录 + 圈号脚注 + 中文排版）。

质量对策（对应计划中的风险，勿删）：
1. 不喂 structure_document_markdown 的 body_md（含「## 书签」TOC 块和 <a id="pN"> 页锚点）
   —— 自己从 _collect_page_blocks 取干净逐页内容，按 level<=3 标题切章
2. markdown 输出用 output_format='xhtml5'，<hr/>/<img/> 自闭合（html5 会留 <br> 不自闭合）
3. 每章 XHTML 用 xml.etree 校验；解析失败则降级为 html.escape 纯文本，绝不毁全书
4. mimetype 首位 + ZIP_STORE 不压缩，其余 ZIP_DEFLATED（Calibre 合规要求）
5. 内嵌 main.css：中文教材语义化样式表（字体回退链 + 标题层级 + 字段块 + 复方块 + 三段式 + 表格 + 夜间模式）
6. 输出层 clean_publish_markdown 兜底清洗（adapter 已清的幂等，脏数据救回来）
7. 目录页（is_toc_page）不进正文，单独生成目录章，贡献大纲
8. 圈号 $\textcircled{N}$ 已在清洗阶段转 [^N]，xhtml 后处理补 epub:type="noteref"+footnote
9. 章节合并：level<=2 标题开新章，level==3 合并入当前章作为 <h2>，不再每条独立成文件
10. 前置内容识别：版权页/扉页/前言/修订说明等归入 front-matter，不混入正文章
12. 语义标注：【字段块】→ p.fld+.fld-k；复方块→ .formula；三段式→ blockquote.yw+ol.zj+.sy；表格→ caption+thead+th
13. 编码安全：标题文本写入 <title> 和 nav 前确保 UTF-8（杜绝 GBK 残留）
14. 目录页单独成章：目录页从正文分离后，单独生成一个"目录"章插入 nav
15. 尾部内容归类：索引、参考文献、附录等归入 back-matter 章
16. 通用化：所有逻辑不依赖特定书名，适用于任何 OCR 中文教材/图书
"""

from __future__ import annotations

import hashlib
import html as _html
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape

from core.output_manager import _collect_page_blocks
from core.text_utils import (
    _MD_HEADING_RE,
    _PAGE_NOISE_RE,
    _looks_like_body_sentence,
    _normalize_title,
    _promote_structural_lines,
    apply_outline_promotion,
    clean_publish_markdown,
    _clean_toc_title,
    extract_outline_from_pages,
    heading_slug,
    is_toc_page,
    _match_outline_title,
    sanitize_markdown_headings,
)

logger = logging.getLogger(__name__)

_XHTML_NS = "http://www.w3.org/1999/xhtml"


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


# 软标题候选：独占一行、偏短、非正文句（句末无标点）、非纯页码/噪声
_SOFT_HEADING_RE = re.compile(r"^(.{2,30})$")
_SOFT_HEADING_EXCLUDE_RE = re.compile(r"[。！？!?，,：:；;、、“”""'\"（）()《》<>]")


def _looks_like_soft_heading(line: str) -> bool:
    """软标题启发式：短行、无句末标点、不含常见标点（避免误把正文当标题）。

    保守判定：只捕捉「像标题」的行，宁可漏判不误判。
    """
    s = line.strip()
    if not _SOFT_HEADING_RE.match(s):
        return False
    if _SOFT_HEADING_EXCLUDE_RE.search(s):
        return False
    # 排除纯数字/罗马数字页码
    if re.fullmatch(r"[\d\s\-－—~～\.·]+", s):
        return False
    return True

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

/* 夜间模式兜底已含于上方 @media 块 */
"""


_CHAPTER_SEQ_RE = re.compile(r"^第\s*([零一二三四五六七八九十百千〇两0-9]+)\s*[章篇部回卷集]")
# 古医籍篇名强特征（金匮类）：「脏腑经络先后病脉证第一」「湿渴病脉证治第二」
# 这类书目录无「第X章」，但篇名固定以「病脉证(并)治第N」结尾，可作权威章识别。
# 允许 OCR 丢序号：「脏腑经络先后病脉证第」也匹配（第+可选的数字）。
_GUJI_PIAN_RE = re.compile(r"^[^#\n]{2,20}?病脉证(?:并治|治)?第(?:[零一二三四五六七八九十百]+)?$")
_CN_NUM = "零一二三四五六七八九十"
_CN_NUM_MAP = {c: i for i, c in enumerate(_CN_NUM)}


def _cn_to_int(s: str) -> int | None:
    """中文数字 → int（支持个位 + 十位组合，目录常见的一~十九/二十/三十）。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_NUM_MAP.get(left, 1) if left else 1
        ones = _CN_NUM_MAP.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_NUM_MAP.get(s)


def _filter_authoritative_outline(outline: list[dict]) -> list[dict]:
    """截断 outline 脏尾部：章序号回退/重复即视为目录段结束。

    实测温病学（GLM OCR）：印刷目录页被识别成结构化标题后，
    extract_outline_from_pages 会连目录页之后的正文标题（「第一章」「绪论」
    等碎片）也误收进 outline 尾部。规则：跟踪已见最大章序号
    （第一章=1、第二章=2…），后续 level≤2 条目的序号 ≤ 已见最大 → 截断。
    【附】等无「第X章」序号的条目不参与序号判定，原样保留。
    """
    if not outline:
        return []
    seen_max = 0
    out: list[dict] = []
    for e in outline:
        e = dict(e)
        title = e.get("title") or ""
        # 去掉标题尾部的目录页码（「第九章 湿热类温病 116」→「第九章 湿热类温病」）
        title = re.sub(r"\s*\d{1,4}$", "", title)
        e["title"] = title
        if e.get("level", 2) <= 2:
            m = _CHAPTER_SEQ_RE.match(title)
            if m:
                seq = _cn_to_int(m.group(1))
                if seq is not None:
                    if seq <= seen_max:
                        break  # 章序号回退/重复 → 目录段结束，丢弃脏尾部
                    seen_max = seq
        out.append(e)
    return out


def _clean_pages_for_chaptering(page_blocks: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """逐页清洗 + 标题提升 + 目录页分离（通用化，不依赖特定书名）。

    返回 (cleaned, outline, toc_pages)：
    - cleaned: [{page_num, content, is_error}, ...]，content 已做结构提升，
      level<=3 标题已显式化为 ## / # 行，供 _split_chapters 切分。
      目录页（is_toc_page）正文不进切章，但其结构已贡献给 outline。
    - outline: 印刷目录大纲 [{title, level, page?}, ...]，供 apply_outline_promotion 标题提升用。
    - toc_pages: 目录页原文内容列表，供单独生成目录章
    """
    # 目录优先大纲：只从 is_toc_page 判定的目录页提取（不扫前 40 页——
    # 那会把目录续页后的正文标题碎片也收进来，且无「第X章」序号的书
    # （金匮「脏腑经络先后病脉证第」）无法靠序号截断脏尾部）。
    # 只判前 40 页：目录页必在书前部，书末的索引/丛书书目页
    # （整页短条目，同样满足 toc_like）不参与，避免误判。
    toc_page_contents = [
        b["content"] for b in page_blocks[:40]
        if not b.get("is_error")
        and is_toc_page(b.get("content") or "",
                        merged_lines=(b.get("engine") == "glm"))
    ]
    outline = extract_outline_from_pages(toc_page_contents or [""])
    # 二次保险：仍按章序号回退截断（温病/伤寒这类有「第X章」的）
    outline = _filter_authoritative_outline(outline)
    keep_norms = {_normalize_title(e["title"]) for e in outline if e.get("title")}

    cleaned: list[dict] = []
    toc_pages: list[dict] = []
    for idx, block in enumerate(page_blocks):
        if block.get("is_error"):
            cleaned.append(block)
            continue
        content = block.get("content") or ""
        if not content.strip():
            continue
        # 目录页判定必须在清洗之前：clean_publish_markdown 的 R5 会删点引线，
        # 删完 is_toc_page 就判不出来了，导致目录页正文混进切章。
        # 只判前 40 页（与上面 outline 提取同窗口）：目录页必在书前部，
        # 书末索引/参考文献/丛书书目页整页短条目同样满足 toc 特征，
        # 判了会把书尾整段内容剔掉（永远的鹰 p178-185 参考文献曾被整段丢弃）。
        # merged_lines：GLM 正文已合并长段，整页短行即可判目录；
        # pdf_text/paddle/rapid 断行来源须再有点引线/页码等条目证据。
        is_toc = idx < 40 and is_toc_page(
            content, merged_lines=(block.get("engine") == "glm"))
        # 输出层兜底清洗（adapter 已清的幂等，脏数据救回来）
        content = clean_publish_markdown(content)
        # 目录页：正文不进切章，但保留原文用于单独生成目录章
        if is_toc:
            toc_pages.append({"page_num": block.get("page_num"), "content": content, "is_error": False})
            continue
        # outline 为空时（无印刷目录/目录页 OCR 丢失）：保留 GLM 自己标的
        # markdown 标题（「## 福柯与萨特」等无结构词标题），不被 sanitize 打回。
        if outline:
            content = sanitize_markdown_headings(content)
            content = _promote_structural_lines(content)
            content = apply_outline_promotion(content, outline)
            # 大纲命中的章名予以保留，避免被 sanitize 打回正文
            content = sanitize_markdown_headings(content, keep_norms=keep_norms)
        else:
            glm_norms = {
                _normalize_title(m.group(2)) for m in
                (_MD_HEADING_RE.match(ln.strip()) for ln in content.splitlines())
                if m
            }
            content = sanitize_markdown_headings(content, keep_norms=glm_norms)
            content = _promote_structural_lines(content)
        cleaned.append({"page_num": block.get("page_num"), "content": content, "is_error": False})
    return cleaned, outline, toc_pages


# 前置内容关键词：版权/扉页/编委/修订说明/前言/序言等
_FRONT_MATTER_RE = re.compile(
    r"^(?:"
    r"版权页|CIP|图书在版编目|责任编辑|封面设计|版次|印次|"
    r"编委|编辑委员会|主编|副主编|"
    r"修订说明|第\S+版修订说明|"
    r"前言|序言|序$|再版前言|"
    r"出版说明|"
    r"目\s*录$"
    r")",
    re.MULTILINE,
)


def _is_front_matter(content: str) -> bool:
    """检测内容是否为前置材料（版权/编委/修订说明等）。"""
    if not content:
        return False
    # 前 500 字符内出现前置关键词
    head = content[:500]
    return bool(_FRONT_MATTER_RE.search(head))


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


def _split_chapters(cleaned_pages: list[dict],
                    options: "EpubOptions | None" = None,
                    outline: list[dict] | None = None) -> list[dict]:
    """按 level<=2 标题切成章节。返回 [{title, md, level, front_matter}, ...]。

    改进策略（减少碎片化，通用化）：
    - level 1/2 标题开新章；level==3 合并入当前章（不再独立成文件）
    - level 3 标题在 md 中保留为 ### 行，由 markdown 渲染为 <h2>
    - 前置内容（版权/编委等）归入 front-matter 章
    - 第一个标题前的内容归入「前言」章（title=None, level=0）
    - 错误页转引用块，归入当前章
    - 空内容章（只有标题无正文）合并到下一个有内容的章
    - options.soft_headings=True 时：对无「第X章」字眼但明显是大标题的
      居中短行/独占行补充开新章（通用材料：网文/散文/论文/古籍等）。
    - outline 非空时（印刷目录权威大纲）：level<=2 标题必须模糊匹配到
      outline 的章级条目才切新章，章名用 outline 完整名；匹配不到的
      裸标题（OCR 拆碎的「第一章」「绪论」等）降为正文，不再各自成章。
      这从根上消掉「学习目标里引用别章名被误切」和「章标题拆两行」两类碎片。
    """
    soft = bool(options is not None and options.soft_headings)
    # 权威章集合：outline 里 level<=2 条目 → {norm: 条目}
    # 目录层级混乱降级：L2 条目过多（>30，正常书 5~20）说明目录被方剂名/小标题
    # 污染（金匮 outline 257 条 L2 只有 14 条真篇名）。此时只信任「篇名/第X章」
    # 类条目当章，其余降为正文——「选择性做，不硬分二级」。
    outline_norms: dict[str, dict] = {}
    if outline:
        l2_entries = [e for e in outline if int(e.get("level", 2)) <= 2]
        chaotic = len(l2_entries) > 30
        for e in l2_entries:
            title = e.get("title") or ""
            if chaotic and not (_GUJI_PIAN_RE.match(title) or _CHAPTER_SEQ_RE.match(title)):
                continue  # 混乱目录只信篇名/第X章
            norm = _normalize_title(title)
            if norm:
                outline_norms[norm] = e
    chapters: list[dict] = []
    current_title: str | None = None
    current_level: int = 0
    current_lines: list[str] = []
    current_front_matter = False
    # 章级标题去重（抄 MD 管线 inject_heading_anchors_and_toc 的 seen_norms 思路）：
    # 同名标题第二次出现时不切新章，降为正文行，避免目录页引用 / 学习目标里的
    # 「第X章」被误提升成重复章（温病学 chapter-17 起的重复"第一章"即此 case）。
    seen_chapter_norms: dict[str, bool] = {}

    def flush() -> None:
        nonlocal current_title, current_level, current_lines, current_front_matter
        md = "\n".join(current_lines).strip()
        if md or current_title is not None:
            chapters.append({
                "title": current_title,
                "md": md,
                "level": current_level,
                "front_matter": current_front_matter,
            })
        current_lines = []
        current_front_matter = False

    for block in cleaned_pages:
        content = block.get("content") or ""
        if block.get("is_error"):
            pn = block.get("page_num", "?")
            err = content or "OCR 未生成结果"
            current_lines.append(f"> ⚠️ 识别失败（页 {pn}）：{err}")
            continue
        if not content:
            continue

        # 检测前置内容
        if _is_front_matter(content) and not current_lines:
            current_front_matter = True

        lines = content.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            m = _MD_HEADING_RE.match(stripped) if stripped else None
            if m:
                title = m.group(2).strip()
                level = len(m.group(1))
                # level<=2 且不是页码噪声 / 正文句 → 开新章
                if (level <= 2
                        and not _PAGE_NOISE_RE.match(title)
                        and not _looks_like_body_sentence(title)):
                    norm = _normalize_title(title)
                    ent = outline_norms.get(norm) if (norm and outline_norms) else None
                    # 古医籍篇名（金匮「脏腑经络先后病脉证第X」）强特征：
                    # 即使 outline 被方剂名污染不含它，也视为权威章切分
                    if ent is None and _GUJI_PIAN_RE.match(title):
                        ent = {"title": title, "level": 1}
                    # 标题拆两行（OCR）：「第一章」+「绪论」=「第一章 绪论」。
                    # 单行匹配失败但形如「第X章」时，拼上下一行再匹配。
                    if ent is None and outline_norms and _CHAPTER_SEQ_RE.match(title):
                        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
                        nxt_m = _MD_HEADING_RE.match(nxt) if nxt else None
                        if nxt_m:
                            joined = title + " " + nxt_m.group(2).strip()
                            joined_norm = _normalize_title(joined)
                            ent = outline_norms.get(joined_norm) if joined_norm else None
                            if ent is not None:
                                i += 1  # 标题占两行，跳过下一行
                    if outline_norms and ent is None:
                        # 不在权威章集合：降为正文（拆碎/引用/OCR 错乱）
                        current_lines.append(line)
                        i += 1
                        continue
                    if ent is not None:
                        # 章名用 outline 清洗后的完整名（去掉序号/点引线页码尾巴）
                        title = _clean_toc_title(ent.get("title") or title)
                    norm = _normalize_title(title)
                    if norm and norm in seen_chapter_norms:
                        # 重复章标题：不切新章，降为正文行
                        current_lines.append(title)
                        i += 1
                        continue
                    if norm:
                        seen_chapter_norms[norm] = True
                    flush()
                    current_title = title
                    current_level = level
                    i += 1
                    continue  # 标题行不进 md
                # level 3 标题保留在 md 中（渲染为 <h2>），不开新文件
            # 软标题（可选）：无 Markdown 标题符号但明显是大标题的独占短行
            elif soft and stripped and _looks_like_soft_heading(stripped):
                # 软标题不与正文句混淆：仅当当前也非空行段时切开
                flush()
                current_title = stripped
                current_level = 1
                i += 1
                continue
            current_lines.append(line)
            i += 1
    flush()

    # 后处理：合并空内容章（只有标题无正文的章合并到下一个有内容的章）
    merged: list[dict] = []
    pending_title: str | None = None
    pending_level: int = 0
    pending_fm: bool = False
    for ch in chapters:
        md = ch.get("md", "").strip()
        if not md and ch.get("title") is not None:
            # 空内容章：暂存标题，等下一个有内容的章
            if pending_title is None:
                pending_title = ch["title"]
                pending_level = ch.get("level", 0)
                pending_fm = ch.get("front_matter", False)
            else:
                # 连续空章：保留最后一个（可能更准确）
                pending_title = ch["title"]
                pending_level = ch.get("level", 0)
                pending_fm = ch.get("front_matter", False)
        else:
            if pending_title is not None:
                # 用暂存的标题替换当前章的标题（保留第一个空章的标题作为章名）
                ch["title"] = pending_title
                ch["level"] = pending_level
                ch["front_matter"] = pending_fm
                pending_title = None
                pending_level = 0
                pending_fm = False
            merged.append(ch)
    # 末尾还有暂存的空章 → 丢弃（尾部空章无意义）

    return merged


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
        # 拆分 tr
        trs = re.findall(r'<tr>(.*?)</tr>', table_content, re.S)
        if len(trs) >= 2:
            first_tr = trs[0]
            # 如果第一行全是 <td>，转为 <th>
            if '<td>' in first_tr and '<th>' not in first_tr:
                first_tr_th = re.sub(r'<td>', '<th>', first_tr)
                first_tr_th = re.sub(r'</td>', '</th>', first_tr_th)
                new_first = f'<thead><tr>{first_tr_th}</tr></thead>'
                old_first = f'<tr>{trs[0]}</tr>'
                table_content = table_content.replace(old_first, new_first, 1)
                table_content = '<tbody>' + table_content.replace(new_first, '', 1).lstrip() + '</tbody>'
                # 清理可能的多余 tbody
                table_content = re.sub(r'</tbody>\s*<tbody>', '', table_content)
        return f'<table>{table_content}</table>'

    body_html = re.sub(r'<table>(.*?)</table>', _table_thead, body_html, flags=re.S)
    return body_html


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
    import markdown  # 局部导入，避免无 epub 需求时强依赖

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

    try:
        # extra 除 attr_list 外全保留：attr_list 会把 OCR 残留花括号
        # （希腊字母 LaTeX 展开后的 {epołoa}）变成 <em epołoa="epołoa"> 非法属性
        # （epubcheck RSC-005 实测伽达默尔著作集）；本项目 md 生成端从不用 attr_list 语法
        body_fragment = markdown.markdown(
            md, output_format="xhtml5",
            extensions=["abbr", "def_list", "fenced_code", "footnotes",
                        "md_in_html", "tables", "sane_lists"],
        )
        # 语义后处理：加粗字段 → p.fld，表标题 → caption，表格 → thead/th
        body_fragment = _postprocess_semantic_xhtml(body_fragment)
        # 圈号脚注后处理：epub:type
        body_fragment = _postprocess_footnotes_xhtml(body_fragment)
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
        # 降级：标题保留 + 正文全转义（但保留节标题为 <h3 id>，供 nav 二级跳转）
        logger.warning("EPUB 章节 XHTML 校验失败，降级为纯文本: %s", e)
        body_html = title_html + _degrade_to_safe(md, section_slugs)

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


def _build_opf(book_id: str, title: str, chapters: list[dict],
               modified: str, cover_path: str | None = None,
               rights: str = "OCR 识别生成，仅供学习参考") -> str:
    """content.opf (纯 EPUB3)：manifest 含 nav + css + 各章，spine 含全部章。

    EPUB3 必填：version=3.0、dcterms:modified、nav(properties=nav)。
    全部章进 spine。
    cover_path：可选封面图（自动识别扩展名写 manifest + cover meta）。
    rights：版权声明，可配（通用材料覆盖默认 OCR 口径）。
    """
    manifest_items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="css" href="Styles/main.css" media-type="text/css"/>',
    ]
    # 封面图（若有）：manifest + meta，阅读器首屏可见
    if cover_path:
        ext = Path(cover_path).suffix.lower().lstrip(".")
        cover_mt = {
            "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "png": "image/png", "gif": "image/gif",
            "webp": "image/webp", "svg": "image/svg+xml",
        }.get(ext, "image/jpeg")
        manifest_items.append(
            f'<item id="cover" href="Images/cover.{ext}" '
            f'media-type="{cover_mt}" properties="cover-image"/>'
        )
    for i in range(len(chapters)):
        manifest_items.append(
            f'<item id="chap-{i}" href="Text/chapter-{i}.xhtml" '
            f'media-type="application/xhtml+xml"/>'
        )
    # spine：全部章（nav 引用必须指向 spine item，否则 epubcheck 报 RSC-011）
    spine_items = "".join(
        f'<itemref idref="chap-{i}"/>' for i in range(len(chapters))
    )

    # 从 title 中提取作者（文件名中通常含作者名）
    # 格式：「书名（第X版）人卫十四五 作者1,作者2」
    creator = ""
    if "," in title:
        # 尝试提取作者：最后一个逗号后的内容
        parts = title.rsplit(",", 1)
        if len(parts) == 2 and len(parts[1].strip()) <= 20:
            creator = parts[1].strip()

    # 清理书名（去掉作者部分）
    clean_title = title
    if creator:
        clean_title = title.rsplit(",", 1)[0].strip()

    meta_extra = ""
    if creator:
        meta_extra = f'<dc:creator>{_xml_escape(creator)}</dc:creator>\n'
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
    """生成 EPUB 电子书。输出 output/epub/{filename}.epub。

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
