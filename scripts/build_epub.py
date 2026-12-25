"""新体例 MD → 精排 EPUB3 转换器（Pandoc 路线）。

契约：docs/md-generation-paradigm.md（front matter `generator: "batch_ocr"` 的 MD）。
旧体例 MD（`## 书签` + 中文 slug，存量 583 本按契约不重出）明确拒绝，不做兼容。

流程：
  1. 预处理（纯函数，可单测）：
     - 拆分 YAML front matter → Pandoc 元数据（title/author/contributor/publisher/year→date/isbn→identifier/lang）
     - 去掉 MD 自带的 `## 目录` 生成目录块（交给 Pandoc --toc 生成导航）
     - `<a id="ch-NNN"></a>` + 标题行 → 标题属性 `## 标题 {#ch-NNN}`（Pandoc 直接得 section id）
     - `<!-- page:N -->` → `<div class="pagebreak" id="page-N" epub:type="pagebreak" ...>`（同页重复只留首次）
     - 其余 HTML 注释删除
  2. 调本机 Pandoc 3.10：`--to epub3 --toc --toc-depth=3 --split-level=2 --mathml --css`
  3. 后处理：扫描生成的 xhtml，在 `nav.xhtml` 里补 `epub:type="page-list"` 导航（Pandoc 不会自己产）
  4. 可选 `--check`：调 EPUBCheck 5.3.0 校验（默认找 tools/epubcheck/epubcheck-5.3.0/epubcheck.jar）

用法：
  python scripts/build_epub.py "output/books/markdown/萨特的世纪 哲学研究.md"
  python scripts/build_epub.py a.md b.md -o output/books/epub --check
  python scripts/build_epub.py a.md -o a.epub --pandoc C:/path/pandoc.exe --json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import html as html_lib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - 缺依赖时在调用点给明确报错
    yaml = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from core.text_utils import html_table_to_markdown  # noqa: E402  （复用 R3.5 的表格转换）

DEFAULT_MD_DIR = PROJECT_ROOT / "output" / "books" / "markdown"
DEFAULT_OUT_DIR = PROJECT_ROOT / "output" / "books" / "epub"
DEFAULT_CSS = Path(__file__).resolve().with_name("epub_style.css")
DEFAULT_EPUBCHECK_JAR = (
    PROJECT_ROOT / "tools" / "epubcheck" / "epubcheck-5.3.0" / "epubcheck.jar"
)


class EpubBuildError(RuntimeError):
    """转换失败（输入体例 / 环境 / Pandoc 报错）。"""


class UnsupportedMarkdown(EpubBuildError):
    """不是 batch_ocr 新体例 MD（旧体例或其它来源）。"""


@dataclass
class PreparedMarkdown:
    fields: dict
    metadata: dict
    markdown: str
    pages: list[int] = field(default_factory=list)


@dataclass
class BuildResult:
    source: Path
    output: Path
    title: str
    page_list: int
    bytes: int
    epubcheck: dict | None = None
    warnings: list[str] = field(default_factory=list)


_FRONT_MATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_TOC_BEGIN_RE = re.compile(r"<!--\s*toc:begin\s*-->")
_TOC_ANY_RE = re.compile(r"<!--\s*toc:begin\s*-->.*?<!--\s*toc:end\s*-->", re.S)
_TOC_HEADING_RE = re.compile(
    r"(?m)^##[ \t]*目录[ \t]*\n(?:[ \t]*\n)*(?:---[ \t]*\n(?:[ \t]*\n)*)?"
)
# 锚点与标题之间允许 0~N 个空行：旧产物无空行（render rules_version<=8），
# 新产物（rules_version 9 起）隔一个空行；两种都要能转
_ANCHOR_HEADING_RE = re.compile(
    r'(?m)^[ \t]*<a id="([^"]+)"></a>[ \t]*(?:\r?\n[ \t]*)+[ \t]*(#{1,6})[ \t]+(.+?)[ \t]*$'
)
_PAGE_MARK_RE = re.compile(r"(?m)^[ \t]*<!--\s*page:(\d+)\s*-->[ \t]*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_PAGE_ID_RE = re.compile(r'\bid="page-(\d+)"')
_PAGEBREAK_HTML = (
    '<div class="pagebreak" id="page-{n}" epub:type="pagebreak" '
    'role="doc-pagebreak" title="{n}"></div>'
)
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]\n]+)\]\(([^)\n]+)\)")
_MD_IMG_RE = re.compile(r"!\[([^\]\n]*)\]\(([^)\n]+)\)")
_BROKEN_EXT_IMG_RE = re.compile(r"!\[([^\]\n]*)\]\((https?://[^\s)]+)\s+([^\s)]+)\)")
_EXT_LINK_RE = re.compile(r"^(?:https?://|mailto:|ftp://)", re.I)
_EXT_IMG_RE = re.compile(r"^https?://", re.I)
_ORPHAN_TR_RUN_RE = re.compile(r"(?:\s*<tr\b[^>]*>.*?</tr\s*>)+", re.S | re.I)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_LEFTOVER_TABLE_TAG_RE = re.compile(
    r"</?(?:table|thead|tbody|tfoot|tr|td|th|caption|colgroup|col)\b[^>]*>", re.I
)


_MATH_SPAN_RE = re.compile(r"(?<!\$)\$([^$\n]+)\$(?!\$)")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _transform_outside_code_fences(body: str, fn) -> str:
    """只对 fenced code block 之外的文本执行转换，避免误伤代码示例里的 #/$/HTML/链接。"""
    if "```" not in body and "~~~" not in body:
        return fn(body)
    lines = body.splitlines(keepends=True)
    out: list[str] = []
    plain_buf: list[str] = []
    fence_char = ""
    fence_len = 0

    def _flush() -> None:
        if plain_buf:
            out.append(fn("".join(plain_buf)))
            plain_buf.clear()

    for line in lines:
        stripped = line.rstrip("\r\n")
        if not fence_char:
            m = _FENCE_OPEN_RE.match(stripped)
            if m:
                marker = m.group(1)
                # CommonMark: backtick fence info string cannot contain backticks
                if marker[0] == "`" and "`" in stripped[m.end():]:
                    plain_buf.append(line)
                    continue
                _flush()
                fence_char = marker[0]
                fence_len = len(marker)
                out.append(line)
            else:
                plain_buf.append(line)
        else:
            out.append(line)
            if re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped):
                fence_char = ""
                fence_len = 0
    _flush()
    return "".join(out)


_INLINE_DOUBLE_DOLLAR_RE = re.compile(r"\$\$([^$\n]+?)\$\$")
_BROKEN_DOUBLE_SINGLE_RE = re.compile(r"\$\$([^$\n]+?)\$(?!\$)")
_PATH_MACRO_RE = re.compile(r"\\(?:[A-Z]{2,}|[A-Z][a-z]*\s+\d)")
_VALID_UPPER_TEX = frozenset({"AE", "OE", "AA", "DH", "NG", "TH", "DJ", "SS"})


def _demote_inline_double_dollars(body: str) -> str:
    """把夹在正文句里的行内 `$$...$$` 降为行内 `$...$`，并修同行残缺的 `$$ expr $`。

    独占一行的块级公式（`$$ ... $$` 或多行 `$$\\n...\\n$$`）完整保留。
    """
    if "$$" not in body:
        return body
    out_lines: list[str] = []
    in_block = False
    for line in body.splitlines(keepends=True):
        s = line.strip()
        if s == "$$":
            in_block = not in_block
            out_lines.append(line)
            continue
        if in_block or "$$" not in line:
            out_lines.append(line)
            continue
        # 独占一行的单个 `$$ ... $$` 块级公式保留原样
        if s.startswith("$$") and s.endswith("$$") and s.count("$$") == 2 and "$" not in s[2:-2]:
            out_lines.append(line)
            continue
        # 行内混排：先把成对的 `$$ expr $$` 降成 `$expr$`
        fixed = _INLINE_DOUBLE_DOLLAR_RE.sub(
            lambda m: "$" + m.group(1).strip() + "$" if m.group(1).strip() else "",
            line,
        )
        # 再修同句里 OCR 误把左 `$` 写成 `$$` 的 `$$ expr $`
        if "$$" in fixed:
            fixed = _BROKEN_DOUBLE_SINGLE_RE.sub(
                lambda m: "$" + m.group(1).strip() + "$" if m.group(1).strip() else "",
                fixed,
            )
        out_lines.append(fixed)
    return "".join(out_lines)


def _is_ocr_path_pseudo_math(inner: str) -> bool:
    """判断 `$...$` 是否其实是 OCR 误包成公式的 Windows/PLC 路径或带中文引号片段。"""
    if "“" in inner or "”" in inner:
        return True
    for m in re.finditer(r"\\([A-Z]{2,})\b", inner):
        if m.group(1) not in _VALID_UPPER_TEX:
            return True
    return False


def normalize_math(body: str) -> str:
    """修 OCR 公式的高频坏形态（Pandoc texmath 失败/不认 → 会在正文露源码）：

    1. `$\\underset{\\cdot}$` 夹在汉字之间（着重号被 OCR 拆坏）：去掉标记与紧随的
       `{字}` 花括号，如 神 + 该标记 + {化} → 神化（海德格尔文集 3301 处）；
    2. 孤立的 `$\\n$` 换行占位（西医外科学习题集 29 处）→ 清掉；
    3. 夹在正文句里的行内 `$$...$$` / 残缺 `$$...$` → 降为行内 `$...$`（独占行块级公式保留）；
    4. 行内 `$…\\tag{编号}$`（Pandoc texmath 不支持行内 \\tag）→ 拆出编号放括号；
       `\\textsuperscript{x}` 在数学模式不合法 → 转为 `^{\\text{x}}`；
       含中文引号或全大写路径宏（如 `\\SYSTEM`、`\\PROFINET`、`\\CM`）的伪公式 → 剥 `$` 还原文本；
    5. `$ ^{①} $` / 定界符内侧有空格带 \\frac 的公式 → Pandoc 不当作公式，露出字面 $…$；
       内容以 `^` `_` 反斜杠 `{` 开头时 trim 两侧空白；末尾悬空 `^`/`_`（`\\mathrm{HCO}_3^`）去掉；
    6. 纯中文且无 LaTeX 记号（`$分离$`）→ 去掉定界符当普通文字（仅限会被 Pandoc 当公式的
       紧贴定界符形态，避免误伤 `花了 $100 买了 $200` 这类双货币符号）。
    """
    if "$" not in body:
        return body
    body = re.sub(r"\$\s*\\underset\{\\cdot\}\s*\$\s*\{([^{}\n]{1,4})\}", r"\1", body)
    body = re.sub(r"\$\s*\\underset\{\\cdot\}\s*\$", "", body)
    body = re.sub(r"(?<!\$)\$\s*\\n\s*\$(?!\$)", "", body)
    body = _demote_inline_double_dollars(body)

    def _fix(match: re.Match) -> str:
        inner = match.group(1)
        stripped = inner.strip()
        if not stripped:
            return match.group(0)
        if _is_ocr_path_pseudo_math(stripped):
            return stripped
        # 去掉末尾残留的字面 `\n`（如 `$(-)\n$`）
        inner = re.sub(r"\\n\s*$", "", inner)
        stripped = inner.strip()
        if not stripped:
            return ""
        tag_suffix = ""
        tag_m = re.search(r"\\tag\{([^{}\n]+)\}\s*$", inner)
        if tag_m:
            tag_text = tag_m.group(1).strip()
            inner = inner[:tag_m.start()].rstrip()
            if tag_text:
                tag_suffix = f"（{tag_text}）"
            stripped = inner.strip()
            if not stripped:
                return tag_suffix
        if "\\textsuperscript{" in inner:
            inner = re.sub(r"\\textsuperscript\{([^{}\n]+)\}", r"^{\\text{\1}}", inner)
            stripped = inner.strip()
        has_tex = bool(re.search(r"[\\^_{}]", stripped))
        if stripped != inner and (stripped[0] in "^_\\{" or has_tex):
            inner = stripped
        # 清理内部或末尾悬空上下标（如 `39^  41^`、`\mathrm{HCO}_3^`）
        inner = re.sub(r"([_^])(?=\s|$)", "", inner)
        if (
            not has_tex
            and inner
            and not inner[0].isspace()
            and not inner[-1].isspace()
            and re.search(r"[\u4e00-\u9fff]", inner)
            and not re.match(r"^\d", inner)
        ):
            return inner + tag_suffix
        if not inner.strip():
            return tag_suffix
        return "$" + inner + "$" + tag_suffix

    return _MATH_SPAN_RE.sub(_fix, body)


def sanitize_images(body: str, *, base_dir: Path | None = None) -> str:
    """移除离线不可用的远程外链图片（如过期 OSS 签名 URL）及缺失的本地图片。

    避免 Pandoc 构建时联网抓取失败后把原始 `![](http://...)` 源码直接吐进正文。
    有 alt 文字时保留 alt，无 alt 时直接删除。
    """
    if "![" not in body:
        return body
    # 跨行折断的远程外链图（如 OCR 把长 OSS 签名 URL 在 `?` 后换行折成两段）
    body = _BROKEN_EXT_IMG_RE.sub(lambda m: m.group(1).strip(), body)

    def _repl(match: re.Match) -> str:
        alt, target = match.group(1).strip(), match.group(2).strip()
        # 去掉可选 title 部分（`path "title"`）
        url_part = target.split()[0] if target else ""
        if not url_part or _EXT_IMG_RE.match(url_part):
            return alt
        if base_dir is not None and not url_part.startswith("data:"):
            candidate = (base_dir / url_part)
            if not candidate.is_file():
                return alt
        return match.group(0)

    return _MD_IMG_RE.sub(_repl, body)


def sanitize_links(body: str) -> str:
    """伪链接去语法留文字：非外链 / 非有效锚点的 [label](target) → label（target）。

    OCR 产物里有 `Sein und Zeit[《存在与时间》](1927)`、`[……](一大段译注)` 这种
    括号文本被当成链接目标的形态；Pandoc 原样转成指向不存在文件的 <a href>，
    EPUBCheck 报 RSC-007（2026-12-26 全量 28 本实测 3 本中招，5 个死链）。
    外链（http/https/mailto/ftp）与能解析到本文锚点的 #链接 保留。
    """
    if "](" not in body:
        return body
    ids = set(re.findall(r"\{#([^}\s]+)\}", body)) | set(re.findall(r'\bid="([^"]+)"', body))

    def _repl(match: re.Match) -> str:
        label, target = match.group(1), match.group(2).strip()
        if _EXT_LINK_RE.match(target):
            return match.group(0)
        if target.startswith("#") and target[1:] in ids:
            return match.group(0)
        return f"{label}（{target}）" if target else label

    return _MD_LINK_RE.sub(_repl, body)


def sanitize_raw_html(body: str) -> str:
    """把 OCR 残留的原始 HTML 表/行安全化（Pandoc 不校验 raw HTML，原样进 XHTML 会挂 EPUBCheck）。

    - 完整 `<table>…</table>` 复用 core.text_utils.html_table_to_markdown（含 rowspan/colspan 展开）；
    - 游离的 `<tr>…</tr>` 连续段包成 `<table>` 再走同一转换（中医外科学习题集实测 79 行）；
    - 残留表标签一律剥掉；`<br>` 统一成 XHTML 自闭合 `<br />`。
    """
    if not body or "<" not in body:
        return body
    if "<table" in body.lower():
        body = html_table_to_markdown(body)

    def _orphan(match: re.Match) -> str:
        wrapped = "<table>" + match.group(0) + "</table>"
        return "\n" + html_table_to_markdown(wrapped) + "\n"

    body = _ORPHAN_TR_RUN_RE.sub(_orphan, body)
    body = _LEFTOVER_TABLE_TAG_RE.sub("", body)
    body = _BR_RE.sub("<br />", body)
    return body


def split_front_matter(text: str) -> tuple[dict, str]:
    """拆出 YAML front matter，返回 (字段 dict, 正文)。"""
    if yaml is None:
        raise EpubBuildError("缺少 PyYAML，无法解析 front matter")
    raw = text.lstrip("\ufeff")
    m = _FRONT_MATTER_RE.match(raw)
    if not m:
        raise EpubBuildError("缺少 YAML front matter（不是 batch_ocr 新体例 MD）")
    try:
        fields = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        raise EpubBuildError(f"front matter 不是合法 YAML：{exc}") from exc
    if not isinstance(fields, dict):
        raise EpubBuildError("front matter 不是 key: value 映射")
    return fields, raw[m.end():]


def build_metadata(fields: dict, fallback_title: str = "") -> dict:
    """front matter → Pandoc 元数据（只保留 OPF 有意义且非空的字段）。"""
    def pick(key: str) -> str:
        value = fields.get(key)
        if value is None:
            return ""
        return str(value).strip()

    meta: dict[str, str] = {}
    title = pick("title") or fallback_title
    if title:
        meta["title"] = title
    for src, dst in (
        ("author", "author"),
        ("contributor", "contributor"),
        ("publisher", "publisher"),
        ("year", "date"),
        ("isbn", "identifier"),
    ):
        value = pick(src)
        if value:
            meta[dst] = value
    meta["lang"] = pick("language") or "zh-CN"
    if meta["lang"].lower().startswith("zh"):
        meta["toc-title"] = "目录"
    return meta


def _parse_toc_depths(toc_block: str) -> dict[str, int]:
    """解析 MD 生成目录：anchor id → 目录深度（4 空格 / 层）。"""
    depths: dict[str, int] = {}
    for line in toc_block.splitlines():
        m = re.match(r"^( *)(\d+)\. \[(.+?)\]\(#([^)]+)\)\s*$", line)
        if m:
            depths[m.group(4)] = len(m.group(1)) // 4
    return depths


def _strip_generated_toc(body: str) -> tuple[str, dict[str, int]]:
    """删掉 MD 自带的 ## 目录 块，并返回它声明的 anchor→深度表（Pandoc 目录层级按它对齐）。"""
    m = _TOC_ANY_RE.search(body)
    if not m:
        return body, {}
    depths = _parse_toc_depths(m.group(0))
    body = _TOC_ANY_RE.sub("", body, count=1)
    body = _TOC_HEADING_RE.sub("", body, count=1)
    return body.lstrip("\r\n"), depths


def _normalize_headings(body: str, toc_depths: dict[str, int]) -> str:
    """<a id> + 标题行 → 标题属性 {#id}，并按 MD 目录深度把标题层级归一成 #/##/###。

    为什么不能照抄原层级：
    - 前置章（前言等）渲染成 ## 却排在 # 篇之前 → Pandoc 会把书名当隐式 H1 根
      插进正文与目录（多出一页只有书名的章节）；
    - 有的书全是 ## 章（没有 #）→ 同样触发隐式书名 H1；
    - 小节层级与目录深度偶尔不同步。
    以 MD 目录的深度为准重排（depth 0 → #，depth 1 → ## …），Pandoc 的 nav 就与
    契约目录逐条同构；目录被 500 条截断时缺项按原层级相对最小层级折算。
    """
    matches = list(_ANCHOR_HEADING_RE.finditer(body))
    if not matches:
        return body
    unmapped = [len(m.group(2)) for m in matches if m.group(1) not in toc_depths]
    min_unmapped = min(unmapped) if unmapped else 1
    pieces: list[str] = []
    pos = 0
    for m in matches:
        anchor, hashes, title = m.group(1), m.group(2), m.group(3).rstrip()
        if anchor in toc_depths:
            depth = toc_depths[anchor]
        else:
            depth = max(0, len(hashes) - min_unmapped)
        level = max(1, min(6, depth + 1))
        # 标题里的纯上标脚注号 `$^{①}$` 转 `<sup>①</sup>`，避免在 nav.xhtml 目录里塞 MathML
        title = re.sub(r"\$\s*\^\{([①-⑳\d]+)\}\s*\$", r"<sup>\1</sup>", title)
        if not (title.endswith("}") and "{#" in title[-48:]):
            title = f"{title} {{#{anchor}}}"
        seg = body[pos:m.start()]
        # 标题前必须有空行：Pandoc 的 blank_before_header 认「空行 + #」才是标题，
        # 否则该行会被并进上一段（论海德格尔实测丢 1 个目录项，2026-12-26）
        if seg and not seg.endswith("\n\n"):
            seg = seg.rstrip("\r\n ") + "\n\n" if seg.strip() else seg + "\n"
        pieces.append(seg)
        pieces.append("#" * level + f" {title}\n\n")
        pos = m.end()
    pieces.append(body[pos:])
    body = "".join(pieces)
    # 非锚点标题行（清洗层判为正文句/代码注释的 `# 字` 行）转义成字面文本：
    # 否则 Pandoc 会把它当标题塞进 nav 与正文（全量实测 3 本多出 4 个假目录项）；
    # 跳过 fenced code block 内部，避免破坏代码里的 `# 注释`。
    def _escape_non_anchor_atx(chunk: str) -> str:
        out_lines: list[str] = []
        for line in chunk.splitlines(keepends=True):
            if re.match(r"^ {0,3}#{1,6}[ \t]", line) and not re.search(r"\{#[^}\s]+\}[ \t]*\r?\n?$", line):
                line = re.sub(r"^( {0,3})(#)", r"\1\\\2", line, count=1)
            out_lines.append(line)
        return "".join(out_lines)

    return _transform_outside_code_fences(body, _escape_non_anchor_atx)


_HEADING_ATTR_LINE_RE = re.compile(r"^#{1,6} (.*?)\s*\{#[^}\s]+\}\s*$")


def _dedupe_heading_repeat(body: str) -> str:
    """删掉「标题后紧跟一段与标题逐字相同」的重复段（OCR/结构层常见副产物）。

    形态：`## 1 萨特的光荣 {#ch-002}` → 空行 → pagebreak div → 空行 → `1 萨特的光荣` → 正文。
    全量 28 本实测 71/852 个标题如此（萨特 17 处）。只在「整段与标题去空白标点后完全相等」
    时删，并保留中间的空行与 pagebreak 定位。
    """
    lines = body.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        m = _HEADING_ATTR_LINE_RE.match(line)
        if not m:
            continue
        title_norm = re.sub(r"[\s\W_]+", "", m.group(1))
        if len(title_norm) < 2:
            continue
        j = i
        while j < len(lines) and (not lines[j].strip() or lines[j].startswith('<div class="pagebreak"')):
            j += 1
        if j >= len(lines) or lines[j].startswith(("#", "<", "|", ">", "!", "```")):
            continue
        k = j
        while k < len(lines) and lines[k].strip():
            k += 1
        block = lines[j:k]
        if any(l.startswith(("#", "<", "|")) for l in block):
            continue
        if re.sub(r"[\s\W_]+", "", "".join(block)) == title_norm:
            out.extend(lines[i:j])  # 保留空行与 pagebreak div
            i = k
    return "\n".join(out)


def prepare_markdown(
    text: str, *, fallback_title: str = "", base_dir: Path | None = None
) -> PreparedMarkdown:
    """新体例 MD → Pandoc 可直接渲染的 Markdown + 元数据。"""
    fields, body = split_front_matter(text)
    generator = fields.get("generator")
    if generator != "batch_ocr":
        raise UnsupportedMarkdown(
            f"不是 batch_ocr 新体例 MD（generator={generator!r}）："
            "旧体例 MD（## 书签 + 中文 slug，存量 583 本）按契约不重出"
        )
    body, toc_depths = _strip_generated_toc(body)
    body = _normalize_headings(body, toc_depths)

    pages: list[int] = []
    seen: set[int] = set()

    def _page_repl(m: re.Match) -> str:
        n = int(m.group(1))
        if n in seen:
            return ""
        seen.add(n)
        pages.append(n)
        return _PAGEBREAK_HTML.format(n=n)

    body = _PAGE_MARK_RE.sub(_page_repl, body)
    body = _transform_outside_code_fences(
        body, lambda s: sanitize_images(s, base_dir=base_dir)
    )
    body = _transform_outside_code_fences(body, sanitize_links)
    body = _transform_outside_code_fences(body, normalize_math)
    body = _transform_outside_code_fences(body, sanitize_raw_html)
    body = _transform_outside_code_fences(body, lambda s: _HTML_COMMENT_RE.sub("", s))
    body = _dedupe_heading_repeat(body)
    body = re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", body).strip() + "\n"
    return PreparedMarkdown(
        fields=fields,
        metadata=build_metadata(fields, fallback_title=fallback_title),
        markdown=body,
        pages=pages,
    )


def find_pandoc(explicit: str | None = None) -> str:
    """按 --pandoc > PANDOC > PATH > 常见安装位置 找 Pandoc。"""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("PANDOC")
    if env:
        candidates.append(env)
    found = shutil.which("pandoc")
    if found:
        candidates.append(found)
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(str(Path(local_appdata) / "Pandoc" / "pandoc.exe"))
    candidates += [
        r"C:\Program Files\Pandoc\pandoc.exe",
        "/usr/bin/pandoc",
        "/usr/local/bin/pandoc",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand))
    raise EpubBuildError("找不到 Pandoc（可用 --pandoc 或 PANDOC 环境变量指定）")


def find_epubcheck_jar(explicit: str | None = None) -> str | None:
    candidates = [explicit, os.environ.get("EPUBCHECK_JAR"), str(DEFAULT_EPUBCHECK_JAR)]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand))
    return None


_BENIGN_PANDOC_WARN_RE = re.compile(
    r"Could not load translations for |The term Abstract has no translation defined\."
)


def _parse_pandoc_warnings(stderr: str) -> list[str]:
    """合并 Pandoc 多行 [WARNING] 并过滤已知良性 zh-CN 翻译提示。"""
    entries: list[str] = []
    for raw in (stderr or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("[WARNING]"):
            entries.append(line)
        elif entries:
            entries[-1] = f"{entries[-1]} {line}"
        else:
            entries.append(line)
    return [e for e in entries if not _BENIGN_PANDOC_WARN_RE.search(e)]
_HEAD_META_RE = re.compile(r'(<meta charset="utf-8"\s*/?>)')
_VIEWPORT_META = '<meta name="viewport" content="width=device-width, initial-scale=1.0" />'


def _inject_viewport_meta(data: dict[str, bytes]) -> bool:
    """给每个 xhtml 的 <head> 补 viewport meta（手机浏览器/WebView 阅读器按设备宽度排版）。

    Pandoc 产出的 XHTML 没有 viewport meta；手机浏览器直开时按 980px 布局再裁到屏宽，
    390px 视口下正文被横向截断（2026-12-26 headless Chrome 实测）。阅读器 App 自己
    会设视口，但补这一行对所有环境都无害。
    """
    changed = False
    for name in list(data):
        if not name.lower().endswith((".xhtml", ".html", ".htm")):
            continue
        text = data[name].decode("utf-8", "replace")
        if 'name="viewport"' in text:
            continue
        new_text, n = _HEAD_META_RE.subn(r"\1\n  " + _VIEWPORT_META, text, count=1)
        if n:
            data[name] = new_text.encode("utf-8")
            changed = True
    return changed


def _rewrite_zip(epub_path: Path, infos: list[zipfile.ZipInfo], data: dict[str, bytes]) -> None:
    """原顺序重写 zip：mimetype 仍第一条且 ZIP_STORED（EPUB OCF 硬约束），再原子替换。"""
    tmp = epub_path.with_name(epub_path.name + ".tmp")
    with zipfile.ZipFile(tmp, "w") as out:
        for info in infos:
            zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            zi.compress_type = (
                zipfile.ZIP_STORED if info.filename == "mimetype" else info.compress_type
            )
            zi.external_attr = info.external_attr
            out.writestr(zi, data[info.filename])
    os.replace(tmp, epub_path)


def _ensure_nav_mathml(data: dict[str, bytes]) -> bool:
    """nav.xhtml 里有 <math> 时给 OPF 的 nav item 补 properties="mathml"（防 OPF-014）。

    Pandoc 会给含公式的正文 xhtml 标 mathml 属性，却漏标 nav（目录标题里带公式时，
    论精神实测：标题 `第一章 $^{①}$` → nav 出现 <math> → OPF-014）。
    """
    nav_name = next((n for n in data if n == "nav.xhtml" or n.endswith("/nav.xhtml")), None)
    opf_name = next((n for n in data if n.lower().endswith(".opf")), None)
    if nav_name is None or opf_name is None:
        return False
    if b"<math" not in data[nav_name]:
        return False
    opf = data[opf_name].decode("utf-8", "replace")
    m = re.search(r'<item\b[^>]*href="[^"]*nav\.xhtml"[^>]*>', opf)
    if not m or "mathml" in m.group(0):
        return False
    tag = m.group(0)
    if 'properties="' in tag:
        new_tag = tag.replace('properties="', 'properties="mathml ', 1)
    elif tag.endswith("/>"):
        new_tag = tag[:-2] + ' properties="mathml" />'
    else:
        return False
    data[opf_name] = opf.replace(tag, new_tag, 1).encode("utf-8")
    return True


def _spine_xhtml_order(data: dict[str, bytes], nav_name: str) -> list[str]:
    """按 OPF <spine> 阅读顺序返回正文 xhtml 路径；无 OPF 或解析失败时回退 zip 条目顺序。"""
    opf_name = next((n for n in data if n.lower().endswith(".opf")), None)
    ordered: list[str] = []
    if opf_name is not None:
        try:
            root = ET.fromstring(data[opf_name])
            opf_dir = posixpath.dirname(opf_name)
            id_to_path: dict[str, str] = {}
            for item in root.iter():
                if item.tag.endswith("}item") or item.tag == "item":
                    iid = item.attrib.get("id")
                    href = item.attrib.get("href")
                    if iid and href:
                        full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else posixpath.normpath(href)
                        id_to_path[iid] = full
            seen: set[str] = set()
            for itemref in root.iter():
                if itemref.tag.endswith("}itemref") or itemref.tag == "itemref":
                    idref = itemref.attrib.get("idref")
                    path = id_to_path.get(idref or "")
                    if (
                        path
                        and path != nav_name
                        and path in data
                        and path not in seen
                        and path.lower().endswith((".xhtml", ".html", ".htm"))
                    ):
                        ordered.append(path)
                        seen.add(path)
        except ET.ParseError:
            ordered = []
    if ordered:
        return ordered
    return [
        name for name in data
        if name != nav_name and name.lower().endswith((".xhtml", ".html", ".htm"))
    ]


_TABLE_BLOCK_RE = re.compile(r"(<table\b.*?</table>)", re.S)


def _wrap_tables_responsive(data: dict[str, bytes], nav_name: str | None) -> bool:
    """给正文 xhtml 的 <table> 外包 <div class="table-wrap">（幂等），让宽表在小屏可横向滑动。"""
    changed = False
    for name in list(data):
        if name == nav_name or not name.lower().endswith((".xhtml", ".html", ".htm")):
            continue
        raw = data[name]
        if b"<table" not in raw:
            continue
        text = raw.decode("utf-8", "replace")
        if 'class="table-wrap"' in text:
            continue
        new_text, n = _TABLE_BLOCK_RE.subn(r'<div class="table-wrap">\1</div>', text)
        if n:
            data[name] = new_text.encode("utf-8")
            changed = True
    return changed


def _inject_titlepage_contributor(data: dict[str, bytes]) -> bool:
    """Pandoc 默认书名页不显示 dc:contributor（译者/编者）；若 OPF 有则补到书名页。"""
    opf_name = next((n for n in data if n.lower().endswith(".opf")), None)
    tp_name = next((n for n in data if "title_page" in n and n.lower().endswith(".xhtml")), None)
    if opf_name is None or tp_name is None:
        return False
    opf = data[opf_name].decode("utf-8", "replace")
    contribs = [
        html_lib.unescape(m.group(1)).strip()
        for m in re.finditer(r"<dc:contributor\b[^>]*>(.*?)</dc:contributor>", opf, re.S)
    ]
    contribs = [c for c in contribs if c]
    if not contribs:
        return False
    tp = data[tp_name].decode("utf-8", "replace")
    if 'class="contributor"' in tp:
        return False
    lines = "\n".join(f'  <p class="contributor">{html_lib.escape(c)}</p>' for c in contribs)
    # 插在最后一个 author 之后；无 author 则插在 title 之后
    author_matches = list(re.finditer(r'<p class="author"[^>]*>.*?</p>', tp, re.S))
    if author_matches:
        pos = author_matches[-1].end()
    else:
        title_m = re.search(r'<h1 class="title"[^>]*>.*?</h1>', tp, re.S)
        if not title_m:
            return False
        pos = title_m.end()
    new_tp = tp[:pos] + "\n" + lines + tp[pos:]
    data[tp_name] = new_tp.encode("utf-8")
    return True


def add_page_list(epub_path: Path) -> int:
    """后处理：viewport meta + 宽表容器 + 书名页译者 + nav page-list + nav mathml 属性（全部幂等）。"""
    epub_path = Path(epub_path)
    with zipfile.ZipFile(epub_path) as zf:
        infos = zf.infolist()
        data = {info.filename: zf.read(info.filename) for info in infos}
    nav_name = next((n for n in data if n == "nav.xhtml" or n.endswith("/nav.xhtml")), None)
    changed = _inject_viewport_meta(data)
    if _wrap_tables_responsive(data, nav_name):
        changed = True
    if _inject_titlepage_contributor(data):
        changed = True
    if nav_name is None:
        if changed:
            _rewrite_zip(epub_path, infos, data)
        return 0
    nav_dir = posixpath.dirname(nav_name)
    entries: list[tuple[int, str]] = []
    for name in _spine_xhtml_order(data, nav_name):
        text = data[name].decode("utf-8", "replace")
        rel = posixpath.relpath(name, nav_dir or ".")
        for m in _PAGE_ID_RE.finditer(text):
            entries.append((int(m.group(1)), f"{rel}#page-{m.group(1)}"))
    result = len(entries)
    if entries:
        nav_text = data[nav_name].decode("utf-8")
        if 'id="page-list"' not in nav_text and "</body>" in nav_text:
            items = "\n".join(f'<li><a href="{href}">{n}</a></li>' for n, href in entries)
            block = (
                '<nav epub:type="page-list" role="doc-pagelist" id="page-list" hidden="hidden">\n'
                f"<ol>\n{items}\n</ol>\n</nav>\n"
            )
            data[nav_name] = nav_text.replace("</body>", block + "</body>", 1).encode("utf-8")
            changed = True
    if _ensure_nav_mathml(data):
        changed = True
    if changed:
        _rewrite_zip(epub_path, infos, data)
    return result


def is_new_paradigm_md(path: str | Path) -> bool:
    """轻量判定是否为 batch_ocr 新体例 MD（只读文首 front matter，不加载全文）。"""
    p = Path(path)
    if not p.is_file() or yaml is None:
        return False
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            head_lines: list[str] = []
            first = f.readline().lstrip("\ufeff")
            if first.rstrip("\r\n") != "---":
                return False
            head_lines.append(first)
            for _ in range(64):
                line = f.readline()
                if not line:
                    return False
                head_lines.append(line)
                if line.rstrip("\r\n").rstrip(" \t") == "---":
                    break
            else:
                return False
        m = _FRONT_MATTER_RE.match("".join(head_lines))
        if not m:
            return False
        fields = yaml.safe_load(m.group(1))
        return isinstance(fields, dict) and fields.get("generator") == "batch_ocr"
    except (OSError, yaml.YAMLError):
        return False


def _is_uptodate(
    src: Path, dst: Path, *, css_path: Path, cover_path: Path | None = None
) -> bool:
    """成品存在非空且不早于源文件/CSS/转换器/封面时视为最新。"""
    try:
        dst_stat = dst.stat()
    except OSError:
        return False
    if dst_stat.st_size == 0:
        return False
    deps = (src, css_path, Path(__file__), cover_path)
    latest_input = max(p.stat().st_mtime for p in deps if p and p.is_file())
    return dst_stat.st_mtime >= latest_input


def build_epub(
    md_path: str | Path,
    out_path: str | Path,
    *,
    pandoc: str | None = None,
    css: str | Path | None = None,
    cover: str | Path | None = None,
    embed_fonts: tuple[str, ...] | list[str] = (),
    toc_depth: int = 3,
    split_level: int = 2,
    check_jar: str | None = None,
) -> BuildResult:
    """单本新体例 MD → EPUB3。失败抛 EpubBuildError（不静默吞）。

    成品安全：先在同目录临时文件里完成 Pandoc → page-list →（可选）EPUBCheck，
    全部成功后才 os.replace 到最终路径；任何一步失败都只清理临时文件，
    **已有的同名成品保持原样**（输出目录里躺着 491 个旧流程 EPUB，不能失手删掉）。
    """
    src = Path(md_path)
    if not src.is_file():
        raise EpubBuildError(f"找不到 MD：{src}")
    text = src.read_text(encoding="utf-8")
    src_dir = src.resolve().parent
    prepared = prepare_markdown(text, fallback_title=src.stem, base_dir=src_dir)
    exe = find_pandoc(pandoc)
    css_path = Path(css) if css else DEFAULT_CSS
    if not css_path.is_file():
        raise EpubBuildError(f"找不到 CSS：{css_path}")
    cover_path = Path(cover) if cover else None
    if cover_path is not None and not cover_path.is_file():
        raise EpubBuildError(f"找不到封面图片：{cover_path}")
    for font in embed_fonts:
        if not Path(font).is_file():
            raise EpubBuildError(f"找不到字体文件：{font}")
    dst = Path(out_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".epubbuild-", suffix=".epub", dir=str(dst.parent))
    os.close(fd)
    tmp_epub = Path(tmp_name)
    chk: dict | None = None
    pandoc_warnings: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="batch_ocr_epub_") as td:
            tmpdir = Path(td)
            pre = tmpdir / "book.md"
            pre.write_text(prepared.markdown, encoding="utf-8")
            meta_file = tmpdir / "meta.json"
            meta_file.write_text(
                json.dumps(prepared.metadata, ensure_ascii=False), encoding="utf-8"
            )
            cmd = [
                exe, str(pre), "-o", str(tmp_epub),
                "--from", "markdown-smart",
                "--to", "epub3",
                "--toc", "--toc-depth", str(toc_depth),
                "--split-level", str(split_level),
                "--mathml",
                "--css", str(css_path.resolve()),
                "--metadata-file", str(meta_file),
                "--resource-path", str(src_dir),
            ]
            for font in embed_fonts:
                cmd += ["--epub-embed-font", str(Path(font).resolve())]
            if cover_path is not None:
                cmd += ["--epub-cover-image", str(cover_path.resolve())]
            try:
                proc = subprocess.run(
                    cmd, cwd=str(src_dir), capture_output=True, text=True,
                    encoding="utf-8", errors="replace",
                )
            except OSError as exc:
                raise EpubBuildError(f"无法启动 Pandoc（{exe}）：{exc}") from exc
            if proc.returncode != 0 or not tmp_epub.is_file() or tmp_epub.stat().st_size == 0:
                raise EpubBuildError(
                    f"Pandoc 失败（exit {proc.returncode}）：{(proc.stderr or '').strip()[:800]}"
                )
            pandoc_warnings = _parse_pandoc_warnings(proc.stderr or "")
        page_count = add_page_list(tmp_epub)
        if check_jar:
            chk = run_epubcheck(check_jar, tmp_epub)
            if not chk["ok"]:
                raise EpubBuildError(
                    f"EPUBCheck 未通过（errors={chk['errors']}, warnings={chk['warnings']}）："
                    + " / ".join(
                        l for l in chk["output"].splitlines()
                        if l.startswith(("FATAL", "ERROR", "WARNING"))
                    )[:600]
                )
        os.replace(tmp_epub, dst)
    except BaseException:
        if tmp_epub.exists():
            tmp_epub.unlink(missing_ok=True)
        raise
    return BuildResult(
        source=src,
        output=dst,
        title=str(prepared.metadata.get("title") or src.stem),
        page_list=page_count,
        bytes=dst.stat().st_size,
        epubcheck=chk,
        warnings=pandoc_warnings,
    )


def run_epubcheck(jar: str, epub_path: str | Path) -> dict:
    """EPUBCheck 5.3.0 校验；返回 {ok, fatal, errors, warnings, returncode, output}。

    本机 Java 读不了中文路径（命令行参数变 `?????` 报 File not found），
    先把 EPUB 复制到纯 ASCII 独立临时目录再校验（并发安全）。
    """
    java = shutil.which("java")
    if not java:
        raise EpubBuildError("找不到 Java（运行 EPUBCheck 需要 Java 环境）")
    epub_path = Path(epub_path).resolve()
    tmp_parent: str | None = None
    if not str(Path(tempfile.gettempdir())).isascii():
        fallback = PROJECT_ROOT / "output" / "_epubcheck_tmp"
        fallback.mkdir(parents=True, exist_ok=True)
        tmp_parent = str(fallback)
    with tempfile.TemporaryDirectory(prefix="epubcheck_", dir=tmp_parent) as td:
        copy = Path(td) / "book.epub"
        shutil.copyfile(epub_path, copy)
        try:
            proc = subprocess.run(
                [java, "-jar", str(Path(jar).resolve()), str(copy)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
        except OSError as exc:
            raise EpubBuildError(f"无法启动 Java 运行 EPUBCheck：{exc}") from exc
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    m = re.search(
        r"Messages:\s*(\d+)\s*fatals?\s*/\s*(\d+)\s*errors?\s*/\s*(\d+)\s*warnings?",
        output,
    )
    fatal = int(m.group(1)) if m else None
    errors = int(m.group(2)) if m else None
    warnings = int(m.group(3)) if m else None
    ok = (proc.returncode == 0 and m is not None
          and fatal == 0 and errors == 0 and warnings == 0)
    return {
        "ok": ok,
        "fatal": fatal,
        "errors": errors,
        "warnings": warnings,
        "returncode": proc.returncode,
        "output": output,
    }


def _resolve_outputs(mds: list[Path], output: str | None) -> list[Path]:
    if output and len(mds) == 1 and output.lower().endswith(".epub"):
        return [Path(output)]
    out_dir = Path(output) if output else DEFAULT_OUT_DIR
    return [out_dir / f"{md.stem}.epub" for md in mds]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build_epub.py",
        description="新体例 MD → EPUB3（Pandoc 路线，默认输出 output/books/epub/）",
    )
    parser.add_argument(
        "md", nargs="*",
        help="新体例 MD 文件或目录（--sync 未指定时默认 output/books/markdown）",
    )
    parser.add_argument("-o", "--output", help="输出 .epub 文件（仅单本）或目录；默认 output/books/epub")
    parser.add_argument("--pandoc", help="Pandoc 可执行文件路径")
    parser.add_argument("--css", help=f"精排 CSS（默认 scripts/{DEFAULT_CSS.name}）")
    parser.add_argument("--cover", metavar="IMAGE", help="封面图片路径（可选）")
    parser.add_argument("--embed-font", action="append", default=[], metavar="FONT",
                        help="嵌入字体文件（可重复；默认不嵌字体）")
    parser.add_argument("--toc-depth", type=int, default=3)
    parser.add_argument("--split-level", type=int, default=2)
    parser.add_argument("--check", action="store_true", help="构建后运行 EPUBCheck")
    parser.add_argument("--epubcheck-jar", help="EPUBCheck jar 路径（默认 EPUBCHECK_JAR 或 tools/epubcheck/...）")
    parser.add_argument("--sync", action="store_true",
                        help="增量同步：自动跳过旧体例 MD 与已是最新的 EPUB")
    parser.add_argument("--force", action="store_true", help="配合 --sync/目录模式强制重建")
    parser.add_argument("-j", "--jobs", type=int, default=1, help="批量构建并发数（默认 1）")
    parser.add_argument("--json", action="store_true", help="结果输出 JSON")
    args = parser.parse_args(argv)

    raw_inputs = [Path(p) for p in args.md]
    if not raw_inputs:
        if args.sync:
            raw_inputs = [DEFAULT_MD_DIR]
        else:
            parser.error("请指定 MD 文件/目录，或使用 --sync")

    has_dir = any(p.is_dir() for p in raw_inputs)
    sync_mode = bool(args.sync or has_dir)
    mds: list[Path] = []
    skipped_legacy = 0
    for p in raw_inputs:
        if p.is_dir():
            for child in sorted(p.glob("*.md")):
                if is_new_paradigm_md(child):
                    mds.append(child)
                else:
                    skipped_legacy += 1
        elif sync_mode and p.is_file() and not is_new_paradigm_md(p):
            skipped_legacy += 1
        else:
            mds.append(p)

    outputs = _resolve_outputs(mds, args.output)
    css_path = Path(args.css) if args.css else DEFAULT_CSS
    cover_path = Path(args.cover) if args.cover else None
    jar: str | None = None
    if args.check:
        jar = find_epubcheck_jar(args.epubcheck_jar)
        if jar is None:
            print("[ERR] 找不到 EPUBCheck jar（用 --epubcheck-jar 或 EPUBCHECK_JAR 指定）",
                  file=sys.stderr)
            return 2

    def _run_one(pair: tuple[Path, Path]) -> tuple[dict, str]:
        md, out = pair
        if sync_mode and not args.force and _is_uptodate(
            md, out, css_path=css_path, cover_path=cover_path
        ):
            return {
                "source": str(md),
                "output": str(out.resolve()),
                "status": "skipped_uptodate",
            }, "skipped_uptodate"
        try:
            res = build_epub(
                md, out, pandoc=args.pandoc, css=args.css, cover=args.cover,
                embed_fonts=args.embed_font, toc_depth=args.toc_depth,
                split_level=args.split_level, check_jar=jar,
            )
            row: dict = {
                "source": str(md),
                "output": str(res.output),
                "title": res.title,
                "page_list": res.page_list,
                "bytes": res.bytes,
            }
            if res.warnings:
                row["warnings"] = res.warnings
            if res.epubcheck:
                row["epubcheck"] = {
                    "ok": res.epubcheck["ok"], "fatal": res.epubcheck["fatal"],
                    "errors": res.epubcheck["errors"], "warnings": res.epubcheck["warnings"],
                }
            return row, "built"
        except EpubBuildError as exc:
            return {"source": str(md), "error": str(exc)}, "failed"

    pairs = list(zip(mds, outputs))
    workers = max(1, min(args.jobs, len(pairs))) if pairs else 1
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_run_one, pairs))
    else:
        outcomes = [_run_one(p) for p in pairs]

    results = [row for row, _ in outcomes]
    built = sum(1 for _, st in outcomes if st == "built")
    skipped_uptodate = sum(1 for _, st in outcomes if st == "skipped_uptodate")
    failed = sum(1 for _, st in outcomes if st == "failed")

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for row in results:
            if "error" in row:
                print(f"[FAIL] {row['source']}: {row['error']}", file=sys.stderr)
                continue
            if row.get("status") == "skipped_uptodate":
                continue
            chk = row.get("epubcheck")
            tail = ""
            if chk:
                tail = (f"  epubcheck={'OK' if chk['ok'] else 'FAIL'}"
                        f"(errors={chk['errors']}, warnings={chk['warnings']})")
            if row.get("warnings"):
                tail += f"  pandoc_warnings={len(row['warnings'])}"
            print(f"[OK] {row['output']}  <- {row['source']}  "
                  f"({row['bytes'] / 1024 / 1024:.2f} MB, page-list {row['page_list']}){tail}")
        if sync_mode or len(pairs) >= 2:
            print(
                f"[SUMMARY] built={built}, skipped_uptodate={skipped_uptodate}, "
                f"skipped_legacy={skipped_legacy}, failed={failed}"
            )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
