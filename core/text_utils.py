"""
文本工具
负责：OCR文本后处理、标题/锚点整理、出版清洗、token估算。

v2 起（.zcode/plans/v2-refactor-final.md T10）：结构恢复（大纲抽取/标题提升/
目录判定）已整体移入 core/generation/（LLM cascade + 质检门），本模块只保留
无 LLM 依赖的基础件：words_to_markdown、inject_heading_anchors_and_toc、
clean_publish_markdown（R1-R16）、is_toc_page_loose（宽松目录判定单点）、
_merge_cross_page_paragraphs（跨页断句合并）。
"""

from __future__ import annotations

import re
import unicodedata
from html import unescape as _html_unescape
from pathlib import Path


def fix_ocr_spacing(text: str) -> str:
    """
    修复OCR识别中常见的字符间多余空格问题。

    例子：
      "O C R" → "OCR"
      "P D F" → "PDF"
      "1 2 3 4 5" → "12345"
      "The quick brown fox" → 不变（正常英文单词）

    原理：找到连续的单个字母/数字被空格隔开的模式（至少3个字符），合并它们。
    类比：就像把被拆散的拼图碎片重新拼回去。
    """
    if not text:
        return text

    def merge_line(line: str) -> str:
        # 匹配：单字符被空格隔开的模式，合并还原。
        # {1,} = 至少2个单字符即合并，"A B" → "AB"；{2,} 太严会漏掉短缩写
        # 负向断言确保不会把正常单词切开："The quick" 不受影响
        pattern = r'(?<![A-Za-z0-9])([A-Za-z0-9])( [A-Za-z0-9]){1,}(?![A-Za-z0-9])'
        return re.sub(pattern, lambda m: m.group(0).replace(' ', ''), line)

    return '\n'.join(merge_line(l) for l in text.split('\n'))


def fix_ocr_punctuation(text: str) -> str:
    """
    修复OCR识别中英文标点误用为中文标点的问题。

    逻辑：如果标点前面或后面是中文字符（CJK），就用中文标点替换英文标点。
    类比：就像把混入中文句子里的英文标点换回正确的中文标点。
    """
    if not text:
        return text

    # CJK字符范围判断
    def is_cjk(ch):
        return bool(re.match(r'[一-鿿]', ch))

    result = list(text)
    length = len(result)

    # 标点映射：英文 → 中文
    punct_map = {
        '.': '。',
        ',': '，',
        ':': '：',
        ';': '；',
        '?': '？',
        '!': '！',
    }

    for i, ch in enumerate(result):
        if ch in punct_map:
            prev_char = result[i - 1] if i > 0 else ''
            next_char = result[i + 1] if i < length - 1 else ''
            # 如果前面或后面是中文字符，替换为中文标点
            if (prev_char and is_cjk(prev_char)) or (next_char and is_cjk(next_char)):
                result[i] = punct_map[ch]

    # 处理英文括号包围中文内容的情况
    # 找到配对的括号，如果内部有中文就替换
    text_out = ''.join(result)
    # 替换 (中文内容) → （中文内容）
    text_out = re.sub(
        r'\(([^)]*[一-鿿][^)]*)\)',
        r'（\1）',
        text_out
    )

    return text_out


def estimate_tokens(text: str) -> int:
    """
    粗略估算token数量。
    类比：token像AI阅读时的"小字块"，太长一次读不完。
    """
    if not text:
        return 0
    chinese_chars = len(re.findall(r"[一-鿿]", text))
    other_chars = len(text) - chinese_chars
    return int(chinese_chars * 1.5 + other_chars * 0.4)


# ═══════════════════════════════════════════════════════════
#  标题 / 书签结构（单通道）
# ═══════════════════════════════════════════════════════════

_CJK_RE = re.compile(r"[一-鿿]")

# 页码噪声：绝不进书签
_PAGE_NOISE_RE = re.compile(
    r"^(?:"
    r"第\s*[零一二三四五六七八九十百千〇两0-9]+\s*页"
    r"|page\s*\d+"
    r"|p\.?\s*\d+"
    r"|—\s*\d+\s*—"
    r"|\d+\s*/\s*\d+"
    r")\s*$",
    re.I,
)

# 后置材料（索引/参考文献/附录等）识别。原定义在 core/epub_generator.py，
# 2026-12-10 迁到纯工具层：消费者是 core/generation/assemble.py（切附录章），
# 与 EPUB 无关；删 EPUB 时不能连带删除。
_BACK_MATTER_RE = re.compile(
    r"^(?:"
    r"索引$|[^\n]*索引|参考文献|主要参考文献|"
    r"附录|附方|后记|跋$|缩略语表|"
    r"[A-Z]\s*$"  # 索引字母标头（A/B/C...单独成行）
    r")",
    re.MULTILINE,
)


def is_back_matter(content: str) -> bool:
    """检测内容是否为后置材料（索引/参考文献/附录等）。"""
    if not content:
        return False
    head = content[:500]
    return bool(_BACK_MATTER_RE.search(head))

# 结构标题（严格）：只认这些，不靠字号/裸数字
# 顺序敏感：更具体的规则放前面（第X节 先于 第X章/篇/…）
_STRUCT_RULES: list[tuple[re.Pattern[str], int]] = [
    # 后缀序号篇名（古籍/类书）：「湿渴病脉证治第二」「脏腑经络先后病脉证第一」
    # 金匮要略各篇格式，序号在末尾。正文行极少以「第X」结尾（全库误伤 5 行/1 本）。
    (re.compile(
        r"^.{2,24}第[零一二三四五六七八九十百]+$"
    ), 2),
    # 第X节 …（章下小节，level 3，nav 嵌套用）
    (re.compile(
        r"^第[零一二三四五六七八九十百千〇两0-9]+\s*节"
        r"(?:\s*[：:\-—]?\s*.{0,36})?$"
    ), 3),
    # 第X章 / 第X篇 / 第X部 / 第X回 / 第X集 …（level 2）
    (re.compile(
        r"^第[零一二三四五六七八九十百千〇两0-9]+\s*[章篇部回卷集]"
        r"(?:\s*[：:\-—]?\s*.{0,36})?$"
    ), 2),
    # 卷名
    (re.compile(r"^第[零一二三四五六七八九十百千〇两0-9]+\s*卷(?:\s*.{0,24})?$"), 1),
    # 中文序号：一、 二、 （一） 1）
    (re.compile(
        r"^[（(]?"
        r"(?:[零一二三四五六七八九十百]+|[0-9]{1,2})"
        r"[)）]?"
        r"[、．.]\s*"
        r".{1,36}$"
    ), 3),
    # 【】块标题：【概念与沿革】【病因病理】【辨证论治】等 → level 3
    (re.compile(
        r"^(?:【[^】]{2,12}】)\s*$"
    ), 3),
    # 中文序号 + 空格 + 章名（无顿号，如「一 探寻方法」「二 野兽」）
    (re.compile(
        r"^[（(]?"
        r"(?:[零一二三四五六七八九十百]+|[0-9]{1,2})"
        r"[)）]?\s+"
        r"[^\d\s#].{1,32}$"
    ), 3),
    # 日期 + 中文序号 + 章名（如「1998年10月21日 一 探寻方法」）
    (re.compile(
        r"^\d{4}年\d{1,2}月\d{1,2}日\s+"
        r"(?:[零一二三四五六七八九十百]+|[0-9]{1,2})\s+"
        r".{1,32}$"
    ), 2),
    # 带层级编号且后有标题词：1.2 标题 / 1. 标题（必须有空白+非数字正文）
    (re.compile(r"^\d{1,2}(?:\.\d{1,2}){1,3}\s+[^\d\s#].{1,40}$"), 3),
    (re.compile(r"^\d{1,2}[\.、]\s+[^\d\s#].{2,40}$"), 3),
    # 英文 Chapter / Section / Part
    (re.compile(
        r"^(?:Chapter|Section|Part|Appendix)\s+"
        r"(?:[IVXLC]+|\d+)(?:[\s:.\-—].{0,40})?$",
        re.I,
    ), 2),
    # 固定结构词（整行或短行）
    (re.compile(
        r"^(?:"
        r"序言?|前言|绪[论言]|导[论言]|引言|绪论|目录|目\s*录|"
        r"结[论语]|后记|跋|致谢|注释|注\s*释|附录|参考文献|"
        r"出版说明|译者[序言]|作者简介|"
        r"CONTENTS|Preface|Introduction|Conclusion|Appendix|Notes|Bibliography|Acknowledgments?"
        r")\s*$",
        re.I,
    ), 2),
]

# 目录行：标题 …… 页码
_TOC_DOT_LINE_RE = re.compile(
    r"^(?P<title>.+?)"
    r"(?:[\s\u3000]*[\.·…．。…]{2,}[\s\u3000]*|[\s\u3000]{2,}|[\s\u3000]+)"
    r"(?P<page>\d{1,4})\s*$"
)
_TOC_HEADER_RE = re.compile(r"^(?:目\s*录|目录|书签|CONTENTS)\s*$", re.I)
# 已注入的 TOC 块（文首）：「## 书签/目录 + 列表 + ---」。
# 幂等检测用：inject_heading_anchors_and_toc 二次调用必须原样返回，
# 否则会把已生成的目录当正文标题，产出嵌套两层目录 + 重复 <a id>
# （2026-12-10 实测 IDEMPOTENT: False）。
_TOC_BLOCK_RE = re.compile(
    r"^##[ \t]*(?:书签|目录)[ \t]*\n\n"
    r"(?:[ \t]*-[ \t]*\[[^\]]+\]\(#[^)]+\)[ \t]*\n)+"
    r"(?:\n[ \t]*>[^\n]*\n)?"
    r"\n[ \t]*---[ \t]*$",
    re.M,
)
# 目录条目上限：存量实测 32 本 >500 条（金融学 1644 条、岳美中全集中 1534 条），
# 目录比正文还长，读者要滚 1600 行才见第一章。超限只截列表，正文锚点照旧全加。
_TOC_MAX_ITEMS = 500
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# 宽松目录页判定（v2 单点定义：evidence 证据收集与跨页合并保护共用同一口径）
# 目录头：容忍 OCR 把「目录」打成「## 目」等
_TOC_HEADER_LOOSE_RE = re.compile(r"^#*\s*(?:目\s*录?\s*|CONTENTS)\s*$", re.I)
# 点引线：连续点/省略号/间隔号
_TOC_DOT_RE = re.compile(r"(?:\.{2,}|…{2,}|·{2,})")
# 目录条目行：短内容 + 尾部页码（GLM 把印刷目录渲染成无点引线的「章名 页码」）
_TOC_ENTRY_NUM_RE = re.compile(r"[\s\.·…．]?\d{1,4}$")
# 丛书总目行：「* 第1卷 形式逻辑和先验逻辑」「——第3卷 …」。
# 单页 ≥3 行即判总目页（见 is_toc_page_loose ④）。
_VOLUME_LINE_RE = re.compile(
    r"^[＊*·\-—\s]*第[一二三四五六七八九十百零〇\d]{1,3}卷\b")


def is_toc_page_loose(content: str) -> bool:
    """宽松目录页判定：四种强特征。

    ① 目录头（含 OCR 打碎的「## 目」）
    ② 点引线行 ≥2
    ③ 目录续页：整页都是「短条目 + 尾部页码」且没有长正文句——
       GLM 常把印刷目录渲染成无点引线的「章名 页码」行，①②都抓不住，
       不加这条章锚点会落到目录页上（K3 温病学实跑踩过）
    ④ 丛书总目：一页列 ≥3 个「第X卷」分卷（2026-12-08《胡塞尔著作集 第4卷》
       实测：第 2 页是第1～8 卷总目，被 LLM 当成本书目录，8 章全锚到第 1 页）
    """
    lines = [l.strip() for l in (content or "").splitlines() if l.strip()]
    if not lines:
        return False
    # ④ 先判：丛书总目页往往既无「目录」头也无点引线
    if sum(1 for l in lines if _VOLUME_LINE_RE.match(l)) >= 3:
        return True
    dot_lines = sum(1 for l in lines if _TOC_DOT_RE.search(l))
    has_header = any(_TOC_HEADER_LOOSE_RE.match(l) for l in lines)
    if has_header or dot_lines >= 2:
        return True
    if any(len(l) > 60 for l in lines):
        return False  # 有长正文句，不是目录续页
    entry_lines = sum(1 for l in lines
                      if 2 <= len(l) <= 40 and _TOC_ENTRY_NUM_RE.search(l))
    return entry_lines >= 6 and entry_lines >= len(lines) * 0.6


def _is_cjk_char(ch: str) -> bool:
    return bool(ch) and bool(_CJK_RE.match(ch))


def _join_line_texts(parts: list[str]) -> str:
    """按中英混排规则拼接同一行内的文字块。"""
    if not parts:
        return ""
    out = parts[0]
    for part in parts[1:]:
        if not part:
            continue
        if not out:
            out = part
            continue
        left = out[-1]
        right = part[0]
        # 中文之间、中文与标点通常不插空格；英文单词之间保留空格
        if (_is_cjk_char(left) or _is_cjk_char(right)
                or left in "([{（【《“‘"
                or right in ")]}）】》”’.,;:!?，。；：！？、"):
            out += part
        elif left.isspace() or right.isspace():
            out += part
        else:
            out += " " + part
    return out.strip()


def _median(values: list[float], default: float = 0.0) -> float:
    if not values:
        return default
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return float((ordered[mid - 1] + ordered[mid]) / 2.0)


def _normalize_title(text: str) -> str:
    """归一化标题，便于目录与正文对齐。

    - 去 HTML/空白/markdown 前缀
    - 去掉开头序号（「1. 黑格尔…」「（一）基本内容」「一、温病」→ 正文无序号标题可对齐）
    - 去掉目录点引线+页码尾巴（「… ( 1 )」「... ( 1 )」「…… 12」）
    """
    s = _HTML_TAG_RE.sub("", text or "")
    s = s.strip().strip("#").strip()
    s = s.replace("　", " ")
    # 去掉开头序号：数字点「1. 」/ 中文括号序号「（一）」/ 中文顿号序号「一、」
    s = re.sub(r"^\d{1,2}[\.、．]\s*", "", s)
    s = re.sub(r"^[（(][零一二三四五六七八九十百]+[)）]\s*", "", s)
    s = re.sub(r"^[零一二三四五六七八九十百]+[、．.]\s*", "", s)
    s = re.sub(r"\s+", "", s)
    s = s.replace("—", "-").replace("–", "-").replace("：", ":").replace("．", ".")
    # 去掉目录常见页码尾巴
    s = re.sub(r"[\.·…．。…]{2,}.*$", "", s)  # 点引线「...（1）」尾巴
    s = re.sub(r"[\.·…．。…]{2,}\d{1,4}$", "", s)
    s = re.sub(r"/\s*\d{1,4}$", "", s)
    s = re.sub(r"\d{1,4}$", "", s) if re.search(r"[章节篇部回卷集节]$", s[:-1] if len(s) > 1 else "") else s
    # 更稳：若末尾是纯页码且前面像标题，去掉
    s = re.sub(r"(?<=[\u4e00-\u9fffA-Za-z])\d{1,4}$", "", s)
    return s.casefold()


def _looks_like_body_sentence(text: str) -> bool:
    """半句话/正文特征 → 不能当标题。"""
    t = text.strip()
    if not t:
        return True
    # 「日期 + 中文序号 + 章名」是章节标题（如「1998年10月21日 一 探寻方法」），先豁免
    if re.match(r"^\d{4}年\d{1,2}月\d{1,2}日\s+[零一二三四五六七八九十百0-9]{1,3}\s+\S", t):
        return False
    if len(t) > 48:
        return True
    if _PAGE_NOISE_RE.match(t):
        return True
    # 纯数字 / 过短噪声
    if re.fullmatch(r"[\d\s\-—/]+", t):
        return True
    # 句号收尾且偏长 → 正文
    if t.endswith(("。", "；", ";", "！", "？", "!", "?")) and len(t) > 12:
        return True
    # 中间有句号，明显是正文被切断
    if "。" in t[:-1] or "；" in t[:-1]:
        return True
    # 「96想。一句话…」这类：数字直接粘汉字且后面像叙述
    if re.match(r"^\d{1,4}[\u4e00-\u9fff]", t) and len(t) > 8:
        return True
    # 逗号很多
    if t.count("，") + t.count(",") >= 2:
        return True
    return False


def classify_heading(text: str, *, allow_font_boost: bool = False,
                     height: float = 0.0, median_h: float = 0.0) -> tuple[bool, int]:
    """判断是否为结构标题。返回 (是标题, markdown层级 1-3)。

    默认不用字号启发式（避免乱标）。allow_font_boost 仅保留接口兼容，默认忽略。
    """
    del allow_font_boost, height, median_h  # 明确不参与判定，避免旧链路干扰
    compact = (text or "").strip()
    compact = _HTML_TAG_RE.sub("", compact).strip()
    compact = re.sub(r"^#+\s*", "", compact).strip()
    if not compact or _looks_like_body_sentence(compact):
        return False, 0
    if _PAGE_NOISE_RE.match(compact):
        return False, 0

    for pattern, level in _STRUCT_RULES:
        if pattern.match(compact):
            return True, level
    return False, 0


# 兼容旧名
def _line_is_heading(text: str, height: float = 0.0, median_h: float = 0.0) -> tuple[bool, int]:
    return classify_heading(text, height=height, median_h=median_h)


def heading_slug(title: str, used: dict[str, int] | None = None) -> str:
    """生成稳定锚点 id（中文保留，去空白）。"""
    raw = _HTML_TAG_RE.sub("", title or "").strip()
    raw = unicodedata.normalize("NFKC", raw)
    raw = re.sub(r"\s+", "-", raw)
    raw = re.sub(r"[^\w\u4e00-\u9fff\-]+", "", raw, flags=re.UNICODE)
    raw = raw.strip("-") or "sec"
    if used is None:
        return raw
    n = used.get(raw, 0)
    used[raw] = n + 1
    return raw if n == 0 else f"{raw}-{n}"


def inject_heading_anchors_and_toc(text: str) -> tuple[str, list[dict]]:
    """给标题加锚点，并生成文首书签 TOC。返回 (新文本, 大纲条目)。

    同名标题只保留第一次出现（书签去重，避免目录页+正文互顶）——后续同名标题
    保留标题样式但不加锚点、不进 TOC，保证 TOC 与 `<a id>` 一一对应。

    幂等：文首已存在 TOC 块（`## 书签`/`## 目录` + 列表 + `---`）时原样返回，
    不重复注入（2026-12-10 修：此前二次调用会嵌套目录 + 重复锚点）。
    """
    if not text or not text.strip():
        return text, []

    # 幂等闸门：已注入过 TOC 直接返回（TOC 恒在文首）
    if _TOC_BLOCK_RE.match(text.lstrip()):
        return text, []

    used: dict[str, int] = {}
    outline: list[dict] = []
    seen_norms: dict[str, dict] = {}  # norm -> first outline item
    body_lines: list[str] = []

    for line in text.splitlines():
        m = _MD_HEADING_RE.match(line.strip())
        if not m:
            body_lines.append(line)
            continue
        level = len(m.group(1))
        title = m.group(2).strip()
        if _PAGE_NOISE_RE.match(title) or _looks_like_body_sentence(title):
            # 保留原行（含 # 前缀）：此前 append(title) 会把章节标题降级成
            # 普通段落（2026-12-10 实测 151/231 本正文出现「TOC 标题当普通行」）
            body_lines.append(line)
            continue
        # 目录本身不当成书签目标重复出现
        if _TOC_HEADER_RE.match(title):
            body_lines.append(line)
            continue

        norm = _normalize_title(title)
        # 已出现过：正文保留标题样式，但书签不重复、不加锚点
        # （TOC 与 <a id> 必须一一对应；教材类「【病因和发病机制】」重复 41 次，
        #   若每条都进目录会刷爆书签）。不再「升级书签名」——那会让 TOC 显示名
        # 与锚点处实际标题不一致（实测 30 本 72 处）。
        if norm and norm in seen_norms:
            body_lines.append(f"{'#' * level} {title}")
            continue

        slug = heading_slug(title, used)
        item = {"level": level, "title": title, "slug": slug}
        outline.append(item)
        if norm:
            seen_norms[norm] = item
        body_lines.append(f'<a id="{slug}"></a>')
        body_lines.append(f"{'#' * level} {title}")

    if not outline:
        return text, []

    toc_lines = ["## 书签", ""]
    for item in outline[:_TOC_MAX_ITEMS]:
        indent = "  " * max(0, item["level"] - 1)
        toc_lines.append(f"{indent}- [{item['title']}](#{item['slug']})")
    toc_lines.append("")
    if len(outline) > _TOC_MAX_ITEMS:
        toc_lines.append(
            f"> 目录条目过多（共 {len(outline)} 条），此处仅列前 {_TOC_MAX_ITEMS} 条；"
            f"其余标题仍带锚点，位于正文。")
        toc_lines.append("")
    toc_lines.append("---")
    toc_lines.append("")

    return "\n".join(toc_lines + body_lines).strip() + "\n", outline


def _detect_columns(items: list[dict]) -> int:
    """检测页面栏数。返回 1（单栏）或 2（双栏）。

    原理：双栏页面在中线附近存在明显「中缝间隙」——左右两簇词各占半区，
    中缝区几乎无词。单栏页面词横跨整宽，无中缝。

    判据：
    - 词数过少（<10）不判双栏，避免误判
    - 页宽近似为 max(x2)
    - 中缝区 = [page_w*0.42, page_w*0.58]
    - 左栏词 = 中心 < page_w*0.5；右栏词 = 中心 >= page_w*0.5
    - 双栏条件：左右栏词数均 > 总数 20%，且中缝区词数 < 总数 8%
    """
    if len(items) < 10:
        return 1
    page_w = max(w["x2"] for w in items)
    if page_w <= 0:
        return 1
    mid_lo, mid_hi = page_w * 0.42, page_w * 0.58
    left = right = mid = 0
    for w in items:
        cx = (w["x1"] + w["x2"]) / 2.0
        if mid_lo <= cx <= mid_hi:
            mid += 1
        elif cx < page_w * 0.5:
            left += 1
        else:
            right += 1
    total = len(items)
    if (left > total * 0.20 and right > total * 0.20
            and mid < total * 0.08):
        return 2
    return 1


def _build_md_from_items(items: list[dict]) -> str:
    """把已规整的 items（含 x1/y1/x2/y2/yc/h/w/text）排成 Markdown。

    排序→聚行→段落合并→标题分块。单栏/双栏各组共用此逻辑。
    """
    if not items:
        return ""
    items = sorted(items, key=lambda w: (w["yc"], w["x1"]))
    median_h = _median([w["h"] for w in items], default=20.0)
    line_tol = max(8.0, median_h * 0.65)

    lines: list[dict] = []
    for item in items:
        if lines and abs(item["yc"] - lines[-1]["yc"]) <= line_tol:
            lines[-1]["words"].append(item)
            ys = [w["yc"] for w in lines[-1]["words"]]
            hs = [w["h"] for w in lines[-1]["words"]]
            lines[-1]["yc"] = sum(ys) / len(ys)
            lines[-1]["h"] = max(hs)
            lines[-1]["y1"] = min(w["y1"] for w in lines[-1]["words"])
            lines[-1]["y2"] = max(w["y2"] for w in lines[-1]["words"])
        else:
            lines.append({
                "words": [item],
                "yc": item["yc"],
                "h": item["h"],
                "y1": item["y1"],
                "y2": item["y2"],
            })

    prepared = []
    for line in lines:
        line["words"].sort(key=lambda w: w["x1"])
        text = _join_line_texts([w["text"] for w in line["words"]])
        if not text:
            continue
        prepared.append({
            "text": text,
            "yc": line["yc"],
            "h": line["h"],
            "y1": line["y1"],
            "y2": line["y2"],
        })

    if not prepared:
        return ""

    median_line_h = _median([ln["h"] for ln in prepared], default=median_h)
    para_gap = max(18.0, median_line_h * 1.15)

    md_parts: list[str] = []
    body_buf: list[str] = []

    def flush_body() -> None:
        nonlocal body_buf
        if not body_buf:
            return
        cjk_ratio = (
            len(_CJK_RE.findall("".join(body_buf)))
            / max(1, len("".join(body_buf)))
        )
        if cjk_ratio > 0.3:
            md_parts.append(_join_line_texts(body_buf))
        else:
            md_parts.append("\n".join(body_buf))
        body_buf = []

    for idx, line in enumerate(prepared):
        is_h, level = classify_heading(line["text"])
        if is_h:
            flush_body()
            title = line["text"].strip("# ").strip()
            md_parts.append(f"{'#' * level} {title}")
            continue

        if body_buf:
            prev = prepared[idx - 1]
            gap = line["y1"] - prev["y2"]
            if gap > para_gap:
                flush_body()
        body_buf.append(line["text"])

    flush_body()
    return "\n\n".join(part for part in md_parts if part).strip()


def words_to_markdown(words: list) -> str:
    """把 OCR 词框排成可读 Markdown。

    规则（类比：先把散落的便利贴按行对齐，再按段落空行切开）：
    1. 检测栏数：双栏页面先分栏，避免左右栏交错
    2. 栏内按纵坐标聚成行
    3. 行内按横坐标拼接
    4. 仅严格结构标题单独成块
    5. 正文按行距合并段落
    """
    items = []
    for raw in words or []:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()
        bbox = raw.get("bbox") or []
        if not text or len(bbox) < 4:
            continue
        try:
            x1, y1, x2, y2 = [float(bbox[i]) for i in range(4)]
        except (TypeError, ValueError, IndexError):
            continue
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        items.append({
            "text": text,
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "yc": (y1 + y2) / 2.0,
            "h": max(1.0, y2 - y1),
            "w": max(1.0, x2 - x1),
        })

    if not items:
        return ""

    # 双栏检测：分栏后各自排版，先左栏后右栏（阅读顺序）
    if _detect_columns(items) == 2:
        page_w = max(w["x2"] for w in items)
        left = [w for w in items if (w["x1"] + w["x2"]) / 2.0 < page_w * 0.5]
        right = [w for w in items if (w["x1"] + w["x2"]) / 2.0 >= page_w * 0.5]
        left_md = _build_md_from_items(left)
        right_md = _build_md_from_items(right)
        parts = [p for p in (left_md, right_md) if p]
        return "\n\n".join(parts).strip()

    return _build_md_from_items(items)


# ═══════════════════════════════════════════════════════════
#  出版物清洗（OCR adapter 入库前 + 输出层兜底共用）
# ═══════════════════════════════════════════════════════════

# 句末标点：用于跨页断句判定（句末则不合并下页首段）
_SENT_END_RE = re.compile(r"[。！？…」』）)】\"'”’]$")
# 行末非句末标点的软换行场景（暂不用于合并，留作扩展）

# R1 源文件元数据：JSON 块含 filename/md5/sha1/zip_password 任一关键字
# 前导可能有英文说明（如 "Some stats ..."），整段一并删。
# 注意：JSON 可能嵌套 3 层（实测《胡塞尔著作集 第4卷》第 207 页），
# 旧正则 `[^{}]*` 只认平铺对象，嵌套块漏删 → 下面改用括号配平扫描。
_META_JSON_KEY_RE = re.compile(
    r"\"(?:filename|filename_decoded|md5|sha1|sha256|zip_password|crc32|filesize)\"\s*:", re.I)
_META_PAGE_MARK_RE = re.compile(
    r"(?i)\b(?:attachments?|stats|file info|filename|filename_decoded|md5|sha1|sha256|"
    r"Document generated by|Anna’s Archive|Anna's Archive)\b")
_U_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})|\\u\{([0-9a-fA-F]{1,6})\}")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def decode_u_escapes(text: str) -> str:
    """把 `\\uXXXX` / `\\u{...}` 还原成真实字符（OCR 把 JSON 转义带进正文时用）。"""
    if not text or "\\u" not in text:
        return text or ""

    def repl(m):
        code = int(m.group(1) or m.group(2), 16)
        if code == 0:
            return ""
        try:
            return chr(code)
        except (ValueError, OverflowError):
            return m.group(0)

    return _U_ESCAPE_RE.sub(repl, text)


def _match_json_brace(text: str, start: int) -> int | None:
    """从 `{` 起做括号配平，跳过字符串内的括号与转义；返回匹配 `}` 下标。"""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    return None


def _strip_source_meta_json(text: str) -> str:
    """删源文件元数据 JSON 块（支持任意嵌套/跨行）；含大量中文的块不动。"""
    if not text or "{" not in text:
        return text or ""
    out: list[str] = []
    i = 0
    while i < len(text):
        j = text.find("{", i)
        if j < 0:
            out.append(text[i:])
            break
        end = _match_json_brace(text, j)
        if end is None:
            # 页末被截断的 JSON（PDF 附件页常见）：没有闭合括号，整段尾部丢弃。
            tail = text[j:]
            if (len(tail) >= 20
                    and len(_META_JSON_KEY_RE.findall(tail)) >= 1
                    and len(_CJK_CHAR_RE.findall(tail)) < 10):
                out.append(text[i:j])
                return "".join(out)
            out.append(text[i:])
            break
        block = text[j:end + 1]
        looks_meta = (len(block) >= 20
                      and len(_META_JSON_KEY_RE.findall(block)) >= 1
                      and len(_CJK_CHAR_RE.findall(block)) < 10)
        out.append(text[i:j])
        i = end + 1 if looks_meta else j + 1
        if not looks_meta:
            out.append("{")
    return "".join(out)


def is_source_meta_page(content: str) -> bool:
    """PDF 附件/交换元数据页：英文说明 + filename/md5/attachments 特征，中文极少。

    典型：Anna's Archive 生成的 PDF 末页（`Document generated by ...` + JSON）。
    正常版权页含大量中文，不会被误判。
    """
    text = content or ""
    if len(text) < 200:
        return False
    if not _META_PAGE_MARK_RE.search(text):
        return False
    body = re.sub(r"\s+", "", text)
    if not body:
        return False
    return len(_CJK_CHAR_RE.findall(text)) / len(body) < 0.02


# 元数据块前的英文说明行（attachments. Some stats ... 这类）。
# 只删「整行都是英文元数据」的行：旧口径 `[^\n]*\bkeyword\b[^\n]*\n` 会命中
# 任何含关键字的整行，2026-12-04 实测把 `## Metadata 管理` 这类中文正文标题
# 连行删掉（只剩下一行正文，标题消失且审核指标全绿）。
_SOURCE_META_LEAD_RE = re.compile(
    r"^[^\n]*\b(?:attachments?|stats|metadata|file info)\b[^\n]*$",
    re.I | re.M,
)


def _drop_source_meta_lines(text: str) -> str:
    """删掉纯英文的源元数据说明行；含中文的行一律保留（可能是正文标题）。"""
    if not text:
        return text
    kept: list[str] = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if (_SOURCE_META_LEAD_RE.fullmatch(body)
                and not _CJK_RE.search(body)):
            continue
        kept.append(line)
    return "".join(kept)
# R2 来源链接行（annas.blog.org / duxu-exclusive 等）
_SOURCE_LINK_RE = re.compile(
    r"^[^\n]*\b(?:annas\.blog\.org|duxu-exclusive\.html|z-lib\.sk|1lib\.sk|z-lib\.org|libgen)[^\n]*$",
    re.I | re.M,
)
# R3 图片占位符/死链：![](page=N,bbox=[...]) 及一切 markdown 图片引用
# （OCR 残留的 ![](images/xxx.jpg) 指向不存在的本地资源，epubcheck RSC-007 实测）
_IMG_PLACEHOLDER_RE = re.compile(r"!\[\]\(page=[^\)]*\)")
_ANY_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]*)\)")
# R3.5b 云端引擎（MinerU）的图片是**裸路径** `images/<hash>.jpg`，不是 markdown
# 图片语法，上面两条清不掉 → 原样进正文就是一串乱码 hash（2026-10-10 中内科学实测）
#
# 字符类只收路径安全字符（字母/数字/._/-）：实测路径后面**紧跟** `<table>` 或
# 中文标点（`images/<hash>.jpg<table>`、`…jpg，见图`），用 `[^\s)\]]*` 这类
# 「排除式」字符类会把 `<table><tr><td>` 乃至后面中文一并吞掉——表格结构全毁。
# 存疑时宁可少清几个字节，也不能吃正文。单点定义：mineru_api 入库前清理同一份。
CLOUD_IMG_PATH_RE = re.compile(r"images/[A-Za-z0-9._/\-]*", re.IGNORECASE)
# R3.5a **我们自己要交付的图片**引用：`![](images/<sha256>.<ext>)`。MinerU 给的图片名
# 就是内容哈希（实测 64 位十六进制），落盘在 output/assets/images/（所有书共用的
# 内容寻址库，见 main._document_ocr_pages），导出时随 md/epub 一起交付。
# R3/R3.5b 是「清 **残留** 死链与裸路径」的规则，**不能连自己人一起清**：
# 原先是无条件 `_ANY_MD_IMG_RE.sub("")` + 裸路径规则，图片引用刚生成就被擦掉，
# 而且擦的顺序还会留下 `![]()`（先删整条语法？不——裸路径规则会钻进语法内部）。
# 故：先把自有引用摘出来（占位），跑完 R3/R3.5b/c 再放回；落盘时再校验文件是否真的存在，
# 缺失的引用在导出层删掉（epubcheck RSC-007 不能靠猜）。
_OWN_IMG_REF_RE = re.compile(r"images/[0-9a-f]{32,64}\.(?:jpg|jpeg|png|webp|gif)", re.I)
_OWN_IMG_HOLD_RE = re.compile(r"\x00img(\d+)\x00")
# md 里的图片语法（alt 任意），捕获目标路径——入库收集（mineru_api 取字节）、
# 导出重写（EPUB ../Images/ 改写、死链丢弃）共用这一份，避免两处口径漂移。
MD_IMG_REF_RE = re.compile(r"!\[[^\]]*\]\((images/[A-Za-z0-9._-]+\.[A-Za-z0-9]{2,5})\)")


def own_image_names(md: str) -> list[str]:
    """md 里引用的自有图片文件名（去重保序；仅 images/<哈希>.<扩展> 形态）。"""
    seen: list[str] = []
    for name in MD_IMG_REF_RE.findall(md or ""):
        if _OWN_IMG_REF_RE.fullmatch(name) and name not in seen:
            seen.append(name)
    return seen


def rewrite_own_image_refs(md: str, resolve) -> str:
    """按 resolve(名字) → 新路径 | None 重写图片引用（None = 该引用整条删掉）。

    导出层用它把 `images/x.jpg` 改写成 `../Images/x.jpg`（EPUB），
    并把找不到文件的引用删掉——留着就是 epubcheck RSC-007 死链。
    """
    def _swap(m: re.Match) -> str:
        name = m.group(1)
        if not _OWN_IMG_REF_RE.fullmatch(name):
            return m.group(0)
        target = resolve(name)
        return "" if target is None else f"![]({target})"

    return MD_IMG_REF_RE.sub(_swap, md or "")


def resolve_own_image_refs(md: str, images_dir, prefix: str = "") -> tuple[str, list[str]]:
    """按资产目录里**真实存在**的文件收口图片引用：缺文件的引用整条删掉。

    → (处理后的 md, 实际存在的图片名列表，去重保序)
    MD 与 EPUB 共用这一套口径：成品里不能留指向不存在文件的图片链接
    （MD 点不开、EPUB 直接 epubcheck RSC-007 报错）。prefix 是导出侧的目录前缀
    （EPUB 章在 OEBPS/Text/ 下，要写 `../Images/`；MD 与 images/ 同级，留空）。
    """
    base = Path(images_dir) if images_dir else None
    present: list[str] = []
    for name in own_image_names(md or ""):
        if base is not None and (base / Path(name).name).is_file():
            present.append(name)

    def _target(name: str) -> str:
        # prefix 为空=与图片同目录，保留原路径；否则换成导出侧目录（EPUB 的 Images/）
        return f"{prefix}{Path(name).name}" if prefix else name

    resolved = rewrite_own_image_refs(
        md or "", lambda n: _target(n) if n in present else None)
    return resolved, present


def _hold_own_image_refs(s: str):
    """把自有图片引用换成占位符，返回 (处理后的文本, 引用列表)。"""
    refs: list[str] = []

    def _swap(m: re.Match) -> str:
        ref = m.group(1)
        if _OWN_IMG_REF_RE.fullmatch(ref):
            refs.append(ref)
            return f"\x00img{len(refs) - 1}\x00"
        return ""  # 其它 markdown 图片引用一律当死链删掉

    return _ANY_MD_IMG_RE.sub(_swap, s), refs


def _release_own_image_refs(s: str, refs: list[str]) -> str:
    return _OWN_IMG_HOLD_RE.sub(lambda m: f"![]({refs[int(m.group(1))]})", s)


def strip_cloud_marks(text: str) -> str:
    """清 MinerU 自留的裸图片路径与表格/图占位标记，**保留自有图片引用**（幂等）。

    入库前（mineru_api）与清洗层共用同一份实现，避免两处口径漂移。
    """
    if not text:
        return text
    held, refs = _hold_own_image_refs(text)
    held = CLOUD_IMG_PATH_RE.sub("", held)
    held = CLOUD_TABLE_MARK_RE.sub("", held)
    # 预留：先清标记，再放回引用——引用内部含有 `images/...`，必须最后还原
    text = _release_own_image_refs(held, refs)
    # 裸路径与正文常粘连，清完会留下多余空格/空行
    text = re.sub(r"[ \t]{2,}\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
# R3.5c MinerU 在 content_list 里的表格占位标记（常与 </table> 粘连；
# 也实测过 `images/simple_table` 这种被当成图片路径输出的形态）
CLOUD_TABLE_MARK_RE = re.compile(r"(?:complex_table|simple_table)", re.IGNORECASE)
# R4 HTML 标签：<div ...>...</div> 等 —— 去标签留内容（成对块级标签）。
# 含表格族/img/a：OCR 残片里的 <a href="p1">、<img width>、<caption> 等错位标签
# 会让 epubcheck RSC-005/007 报错（K3 温病学/回归实跑踩过）
# sub/sup/u/s 等内联标签 09-18 补入：OCR 输出的 <sub> 常无闭合（如
# 「K<sub>n}$elimination」），漏洗会让 markdown 透传未闭合标签 →
# _chapter_to_xhtml 的 ET 校验失败 → 整章降级为纯文本（中药药理学实测）
# 标签名后只允许「合法属性列表」或直接闭合。旧口径 `\b[^>]*>` 把标签名到
# `>` 之间的一切都当属性吞掉——2026-12-04 实测 `设 a<b 且 c>d 时成立` 只剩
# `设 ad 时成立`（`<b 且 c>` 被当 `<b>` 标签删除），且质量门/交付判定全绿。
_HTML_TAG_ATTR = (
    r"(?:\s+[A-Za-z_:][-A-Za-z0-9_:.]*"
    r"(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'>]+))?)*"
)
_HTML_BLOCK_TAG_RE = re.compile(
    r"</?(?:div|span|p|center|font|b|i|strong|em|a"
    r"|sub|sup|u|s|small|big|mark|del|ins"
    r"|table|thead|tbody|tfoot|caption|tr|td|th|img|figure|figcaption"
    # 云端表格常整段包一层文档壳 `<html><body><table>…</table></body></html>`
    # （云端文档级引擎实测）。不清掉会被 R12 转义成
    # `&lt;html&gt;&lt;body&gt;` 实体印进成品正文——这里必须**先于 R12** 去掉。
    r"|html|body|head|meta|link)"
    + _HTML_TAG_ATTR + r"\s*/?>")
# R5 目录点引线 + 页码：行内 「··· 28」 / 「... 28」 / 「. . . 28」
# 保留标题，只删点引线和页码尾巴
_TOC_DOTS_TAIL_RE = re.compile(
    r"[\s\u3000]*[·\.…．。]{2,}[\s\u3000]*\d{1,4}\s*$"
)
# 纯点引线+页码行（整行就是目录噪声，删整行）
_TOC_DOTS_ONLY_LINE_RE = re.compile(
    r"^\s*[·\.…．。\s\u3000]{2,}\d{1,4}\s*$"
)
# R6 LaTeX 圈号：$\textcircled{N}$ → markdown 脚注引用 [^N]
# 实测世纪.epub 有三种包裹：紧贴 $\textcircled{1}$、带空格 $ \textcircled{1} $、
# 上标 $^{\textcircled{1}}$。核心 \textcircled{N} 一致，外围 $...$ 与可选 ^{} / 空格放宽。
# 落定由 R14 负责：没有定义行的 [^N] 会回退成 ①（绝大多数书属此列）。
_LATEX_CIRCLED_RE = re.compile(r"\$\s*\^?\{?\\textcircled\{(\d+)\}\}?\s*\$")
# R7 接页标记
_PAGE_CONT_RE = re.compile(r"【接上页】|【接下页】")
# R8 孤立页码行（纯数字 / 「— 057 —」 这类）
_LONE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:—\s*\d{1,4}\s*—|\d{1,4})\s*$"
)
# R14 圈码回退：没有定义的 [^N] 还原成印刷体圈码。
# 依据（2026-12-10 存量 583 本实测）：65443 处 [^N] 引用里 **0 条** [^N]: 定义行；
# 引用后紧跟的文本绝大多数是正文续句（首字 Top5 = ，/这/在/的/因），
# 抽成定义等于把正文搬去章末——全库只有 5 处像真的行内注释。
# 而纸书原本印的就是 ①（行首词解「①头项强痛：…」、参考书目、CIP 均是），
# 回退既与纸书一致，也不产生悬空脚注。
_CIRCLED_DIGITS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳㉑㉒㉓㉔㉕㉖㉗㉘㉙㉚㉛㉜㉝㉞㉟"
_FOOTNOTE_REF_RE = re.compile(r"\[\^(\d+)\]")
_FOOTNOTE_DEF_RE = re.compile(r"(?m)^[\s\u3000]*\[\^(\d+)\]:")
# R15 页眉页脚：跨页重复的书名/刊头/水印。
# 判据（2026-12-10 存量 583 本实测）：4-40 字、非 Markdown 结构、出现次数 >
# max(20, 行数×0.5%)、**中位间隔 ≥20 行**且 MAD/中位 ≤0.15。
# 「中位间隔」把每 1-3 行重复一次的正文标签排除（`分析师：` gap=2、
# `江苏社会科学` gap=3）；「间隔均匀」把按题型成簇出现的答案键排除
# （`答案：C。` 658 次但 cv=0.7+）。实测命中 27 条 4609 行，全是书名/刊头/水印，
# 零正文误伤；首现保留（多是真书名或章名）。
_PAGE_HEADER_STRUCT_RE = re.compile(
    r"^(?:[#>\-*|!<]|【|［|\[|[一二三四五六七八九十百]+[、.\u3000]"
    r"|（[一二三四五六七八九十]+）|\([一二三四五六七八九十0-9]+\)"
    r"|\d+[.、．]|[A-Z][.、])")
# 装饰页码（`· 207 ·`，牛津法律理论词典 971 次）；`— 057 —` 已由 R8 处理
_DECO_PAGE_NUM_RE = re.compile(r"^\s*[·•⋅—–-]\s*\d{1,4}\s*[·•⋅—–-]\s*$")
# 行内连排页码：`以往·201·201·201·…`（同书 971 次，OCR 把页脚页码灌进正文）。
# 连续 ≥3 个才动——单个 `·201·` 可能是正常的边注标记。
_PAGE_NUM_RUN_RE = re.compile(r"(?:[·•⋅]+\s*\d{1,4}\s*){3,}[·•⋅]*")
# R16 超长行重排。阈值取 2000 而非 500：500-2000 区间有 27918 行，抽样是
# 学术书正常长段落（《1844年经济学哲学手稿》《知觉现象学》一段上千字），
# 切开等于重排作者段落结构；>2000 只有 153 行、句号密度 80-1251，是 OCR 并段。
_REFLOW_THRESHOLD = 2000
_REFLOW_TARGET = 300
# R9 伪链接：OCR 引注把「（见 p.159）」识别成 [text](p.159) 这类 markdown 链接，
# 渲染成非法/死 URL（epubcheck RSC-020/RSC-007 实测）。去链接语法、保留文字。
_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,80})\]\(([^)\n]{1,120})\)")
# 合法链接目标：锚点 / 绝对 URL / 带常见文件扩展名的相对路径
_LINK_TARGET_OK_RE = re.compile(
    r"\.(?:html?|xhtml|css|png|jpe?g|gif|svg|webp|md|pdf|epub|txt)$", re.I)
# R12 尖括号残片：OCR 把 ‹..› / 书名号 / 人名标注识别成 <...>（实测 <d>、
# <sein>、<Nichtgruendenköennen>、<patrick abercrombie>、<january 2003>）。
# 未闭合、无值属性都会被 markdown 透传 → ET 校验失败 → 整章降级
# （09-18 中药药理学/冷战国际史研究/形而上学导论等实测）。
# 处理：白名单内的真标签原样保留，其余**转义成文本**——保内容、不丢字
# （「<畸形>」这类正文尖括号必须留下来，删掉会丢字，回归测试锁住）。
_HTML_ANY_BRACKET_RE = re.compile(r"</?[^<>\n]{1,80}>")
_HTML_KEEP_TAGS = frozenset((
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr", "img",
    "ul", "ol", "li", "dl", "dt", "dd", "blockquote", "pre", "code",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption",
    "em", "strong", "b", "i", "u", "s", "sub", "sup", "a", "abbr",
    "aside", "div", "span",
))


def _escape_stray_brackets(s: str) -> str:
    """R12：白名单外的尖括号片段转义为文本。

    `<d>` / `<sein>` / `<patrick abercrombie>` / `<january 2003>` 都不是
    合法 HTML 标签，保留原样会被 markdown 当标签透传而毁掉 XHTML；转义后
    在正文里原样显示（内容不丢），EPUB/TXT 都不再因此降级。

    必须**单遍逐字扫描**而不是「正则匹配 `<...>` 再整段转义」：后者只处理
    有闭合 `>` 的片段，同一行剩下的 `<` 要等下一遍清洗才被转义，而每遍都把
    已转义的 `&lt;` 再转一层 `&amp;lt;`（实测 fid 1080 p338 的
    `a_{1} < a_{2} < a_{3} < …`，三遍清洗后变成 `&amp;lt;`，非幂等）。
    现在每个 `<`/`>` 在**一次**调用里就被定死（白名单标签除外），再跑一遍
    不会变化；也不再动 `&`，避免把已有实体二次转义。

    例外：**行首的 `>` 是 markdown 引用块标记**，必须原样保留，否则
    `> 引用` 会先变成 `&gt; 引用`、markdown 再按普通段落渲染（实测
    `test_epub_error_page_as_quote`：识别失败页的引用块整块丢失）。
    """
    def _line_leading(s: str, i: int) -> bool:
        """i 前到行首只有 ≤3 个空格（CommonMark 引用标记缩进上限）。"""
        j = i
        while j > 0 and s[j - 1] == " " and i - j < 3:
            j -= 1
        return j == 0 or s[j - 1] == "\n"

    out: list[str] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "<":
            m = _HTML_ANY_BRACKET_RE.match(s, i)
            if m is not None:
                text = m.group(0)
                inner = text[1:-1].lstrip("/")
                name = re.split(r"[\s/]", inner, 1)[0].lower()
                out.append(text if name in _HTML_KEEP_TAGS
                           else text.replace("<", "&lt;").replace(">", "&gt;"))
                i = m.end()
                continue
            out.append("&lt;")
        elif ch == ">":
            out.append(">" if _line_leading(s, i) else "&gt;")
        else:
            out.append(ch)
        i += 1
    return "".join(out)
# R13 孤立空标题行：某个符号被 OCR 识别成单独一行 #（实测中医各家学说
# 「…甘温之人\n\n#\n参、羊肉…」），会渲染成空的 <h1>，并把一句话劈成
# 两段（EPUB 里那一章就出现 <h1></h1>，09-18 用户实测）。
# 空标题行后面紧跟非空行 → 说明它是插在句子中间的，连同其前换行一并删掉，
# 上下文重新连成一段；两侧本来就是独立段落（后侧有空行）的只删标题行。
_EMPTY_HEADING_BLOCK_RE = re.compile(r"\n+[ \t]*#{1,6}[ \t]*\n(?=\S)")
_EMPTY_HEADING_LINE_RE = re.compile(r"^[ \t]*#{1,6}[ \t]*$", re.M)


def _md_link_target_ok(url: str) -> bool:
    u = url.strip()
    if not u:
        return False
    if u.startswith(("#", "http://", "https://", "mailto:", "/")):
        return True
    # 相对资源必须有文件扩展名——「p.159」「p. XVII」「见附录」都不是链接
    return bool(_LINK_TARGET_OK_RE.search(u))


# R10 LaTeX 残片：\mathrm{Z} → Z、\dot{x} → x、$...$（数学式）→ 内容。
# 学术书 OCR 常带 LaTeX，渲染后 \mathrm 会变成非法 XHTML 属性（epubcheck RSC-005 实测）
_LATEX_CMD_BRACE_RE = re.compile(r"\\[a-zA-Z]+\{([^{}]*)\}")
# 裸命令只在「像 LaTeX 上下文」时删：命令后必须紧跟空白/花括号/上下标/括号/
# 行尾，且前面不能是路径字符（字母、数字、盘符冒号）。旧口径 `\\[a-zA-Z]+`
# 无条件删，2026-12-04 实测把 `C:\Users\name` 删成 `C:`、把 Python 代码里的
# `"\n"`/`\d` 转义一起吃掉。真公式在 R0 已被隔离，这里的漏删只影响观感。
_LATEX_CMD_RE = re.compile(r"(?<![A-Za-z0-9:])\\[a-zA-Z]+(?=[\s{_\[\]()}]|$)")
_MATH_DOLLAR_RE = re.compile(r"\$([^$\n]{1,120})\$")

# ── 公式区间保护（2026-11-29）──────────────────────────────────────────
# 原先 R10 把 LaTeX 一律当 OCR 噪声删掉，对数学书等于销毁公式：
#   \in/\leq/\sum 整条消失、\frac{a}{b} → a{b}，
# 42 本数学书的成品就是这样被毁的（泛函分析 2662 行以 "latex" 结尾）。
# 现在改为：先把 $..$ / $$..$$ 抠成占位符保护 → 只清区间外的残片 → 还原。
_MATH_HOLD_RE = re.compile("\ue000(\\d+)\ue001")
# 块级先于行内；行内排除 \$（转义美元）与 $ 后紧跟空白（金额 "$ 100"）
_BLOCK_MATH_RE = re.compile(r"\$\$.+?\$\$", re.S)
_INLINE_MATH_RE = re.compile(r"(?<![\\$])\$(?![$\s])[^$\n]{1,2000}?(?<![\\$])\$")
# mineru_api 的 _walk_text 曾把 text_format 值当正文拼在公式后面（"…\\end{array}latex"），
# 粘连的图片路径一并吞掉
_LATEX_MARK_RE = re.compile(r"latex(?:images/[A-Za-z0-9._/-]+)?")
_MATH_END_SENTINEL = "\ue002"
# LaTeX 的 \(..\) / \[..\] 定界符统一成 $..$ / $$..$$（MinerU 两种都出现过）
_PAREN_MATH_RE = re.compile(r"\\\((.*?)\\\)", re.S)
_BRACKET_MATH_RE = re.compile(r"\\\[(.*?)\\\]", re.S)
_CJK_RE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
_HAS_MATH_CMD_RE = re.compile(r"\\[a-zA-Z]+|\\[{}]|[\^_]")
# 无标记残片必须「像完整的数学式」才敢包：`e^`（悬空上标）、`K =`（悬空运算符）
# 包成 $..$ 后 MathML 必失败，还会让成品出现 $e^$ 这种噪声
_STRONG_MATH_RE = re.compile(r"\\[a-zA-Z]+|\\[{}]|[^\W_]\s*[\^_]\s*(?:[^\W_]|\(|\{)")
# HTML 残片 / 路径 / 属性赋值绝不可能是公式（`<div><img src="imgs/img_in_x.jpg" />`
# 里的下划线会被 _STRONG_MATH_RE 误判，实测把整段 HTML 包成了数学）。
# 注意不能简单禁掉 `<` `>`：`\frac{2}{3} > \frac{\pi}{ab-1}` 这类比较式很常见。
_NOT_MATH_RE = re.compile(r"</?[a-zA-Z][^>]*>?|://|images/|\b\w+\s*=\s*[\"']")
# 只靠上下标判定的短片段：限定字符集与长度，避免把 file_name 这类标识符当公式
_SHORT_MATH_CHARS_RE = re.compile(r"^[\sA-Za-z0-9()\[\]{}^_+\-*/=<>.,|'\\]+$")
_BARE_MATH_RUN_RE = re.compile(r"[^\u3000-\u303f\u4e00-\u9fff\uff00-\uffef\n]+")
# 必须带参数、被截断时不能留在公式尾部的命令（`\text` 后面没花括号是非法 LaTeX）
_ARG_CMDS = (
    "text", "textrm", "textbf", "textit", "mathrm", "mathbf", "mathit", "mathbb",
    "mathcal", "operatorname", "left", "right", "begin", "end", "tag", "frac",
    "sqrt", "overline", "underline", "textcircled", "hat", "bar", "vec", "dot",
    "hat", "widehat", "widetilde", "boxed", "substack",
)
_DANGLING_CMD_RE = re.compile(r"\\(?:{})$".format("|".join(_ARG_CMDS)))


def _text_group_before(text: str, i: int) -> int | None:
    """i 处的中文若落在 `\\text{…}` 里，返回该组起点（命令符位置），否则 None。

    公式里的中文注解（`\\text{当}`）会让「向左扫到中文就停」提前截断，
    `\\begin{array}` 整块被切成两半。整组跳过才能拿到完整公式。
    """
    m = re.search(r"(\\[a-zA-Z]+)\s*\{([^{}]*)$", text[:i])
    if not m:
        return None
    close = text.find("}", i)
    if close < 0 or "{" in text[i:close]:
        return None
    return m.start()



def hold_math_spans(text: str) -> tuple[str, list[str]]:
    """把 `$$..$$` / `$..$` 换成私有区占位符，返回 (文本, 片段列表)。

    R11 会删控制字符、R12 会转义尖括号、markdown 会吃掉反斜杠——公式内容必须
    在这之前整段隔离，否则 `\\{` `\\_` 会被当转义或强调拆掉。
    """
    spans: list[str] = []

    def _hold(m):
        spans.append(m.group(0))
        return f"\ue000{len(spans) - 1}\ue001"

    def _hold_inline(m):
        # 夹着中文又没有命令符/上下标的不是公式（"$100 元，$" 这类金额配对），不保护
        inner = m.group(0)[1:-1]
        if _CJK_RE.search(inner) and not _HAS_MATH_CMD_RE.search(inner):
            return m.group(0)
        return _hold(m)

    out = _BLOCK_MATH_RE.sub(_hold, text)
    out = _INLINE_MATH_RE.sub(_hold_inline, out)
    return out, spans


def release_math_spans(text: str, spans: list[str]) -> str:
    """还原 hold_math_spans 抠出的公式片段（片段缺失时保留占位符原样）。"""
    if not spans:
        return text
    return _MATH_HOLD_RE.sub(
        lambda m: spans[int(m.group(1))] if int(m.group(1)) < len(spans) else m.group(0),
        text)


def _trim_math_span(seg: str) -> str:
    """去掉截断处残留的噪声，但**保留合法花括号**。

    边界只能从「必然非法」的一侧切：公式绝不会以 `}` 开头（那是从 `\\text{中文}`
    中间切开留下的），却也绝不会以 `{` 结尾。而结尾的 `}` 常常是合法的
    `\\end{array}`，删了就把公式拆坏（实测 `\\end{array}` → `\\end{array$$}`）。
    """
    seg = seg.strip()
    seg = re.sub(r"^[\s\}\]\),.;:]+", "", seg)      # 前导 } 必然是残片
    seg = re.sub(r"[\s,.;:=+\-*/<>]+$", "", seg)    # 尾部标点/悬空运算符挪回正文
    if seg.endswith("{") and seg.count("{") > seg.count("}"):
        seg = re.sub(r"[\s{]+$", "", seg)
    # 尾部吊着 `\text` / `\frac` 这类必须带参数的命令 → 该命令是截断残片
    seg = _DANGLING_CMD_RE.sub("", seg).rstrip()
    return seg


def _split_math_run(seg: str) -> tuple[str, str, str, str]:
    """把一段候选切成 (前导空白, 公式前噪声, 公式核心, 尾部噪声+空白)。

    尾部标点（`, .`）与残留花括号留在噪声里，不随公式进入 `$..$`——
    否则把一个逗号卷进 MathML 会让公式解析失败。
    """
    lead = seg[:len(seg) - len(seg.lstrip())]
    tail_ws = seg[len(seg.rstrip()):]
    body = seg.strip()
    core = _trim_math_span(body)
    if not core:
        return lead, body, "", tail_ws
    i = body.find(core)
    if i < 0:
        return lead, body, "", tail_ws
    return lead, body[:i], core, body[i + len(core):] + tail_ws


def delimit_bare_latex(text: str) -> str:
    """给无定界符的裸 LaTeX 补 `$..$`，并清掉 mineru 遗留的 `latex` 标记。

    两条来源：
      1. 已有 `latex` 结束标记的（存量 1652 页）——标记就是右边界，向左扫到中文/
         空行为起点，可靠；
      2. 无标记的裸残片（93 页）——按不含中文的连续段切分，段内有命令或上下标
         才算公式，否则留给原清洗逻辑（不猜）。

    幂等：已带 `$..$` 的先被 hold 成占位符，不在扫描范围内；第 ① 步产出的公式
    也立刻转成占位符，防止第 ② 步在外面再套一层 `$`。
    """
    if not text:
        return text
    text = _BRACKET_MATH_RE.sub(lambda m: f"$${m.group(1).strip()}$$", text)
    text = _PAREN_MATH_RE.sub(lambda m: f"${m.group(1).strip()}$", text)
    text, kept = hold_math_spans(text)

    def _hold_formula(body: str) -> str:
        # 跨行或含 \\ 行分隔的必是独立公式 → 用 $$，同时保证二遍清洗不再套一层
        span = f"$${body}$$" if ("\n" in body or "\\\\" in body) else f"${body}$"
        kept.append(span)
        return f"\ue000{len(kept) - 1}\ue001"

    # ① 有 latex 结束标记的：先换哨兵，再从哨兵左扫截取
    def _mark(m):
        ctx = text[max(0, m.start() - 40):m.start()]
        # 英文句子里 "latex" 前面必有空格；公式后面则直接粘连（`…=8 4 。latex`
        # `…- c,latex`）。再加上「前文有命令符/上下标/等号」这条，覆盖纯算术式
        # （`7 0 + (1 0 + 4) = 8 4 。latex` 里没有任何反斜杠）。
        glued = bool(ctx) and not ctx[-1].isspace()
        if glued or _HAS_MATH_CMD_RE.search(ctx) or re.search(r"[=<>]", ctx):
            return _MATH_END_SENTINEL
        return m.group(0)

    text = _LATEX_MARK_RE.sub(_mark, text)

    while _MATH_END_SENTINEL in text:
        pos = text.index(_MATH_END_SENTINEL)
        i = pos
        while i > 0:
            ch = text[i - 1]
            if _CJK_RE.match(ch):
                # 中文若落在 \text{…} 注解里，整组跳过继续左扫，否则公式被切断
                grp = _text_group_before(text, i)
                if grp is not None:
                    i = grp
                    continue
                break
            if ch == "\n" and text[max(0, i - 2):i] == "\n\n":
                break
            i -= 1
        lead, before, core, after = _split_math_run(text[i:pos])
        if (core and _HAS_MATH_CMD_RE.search(core) and "\ue000" not in core
                and not _U_ESCAPE_RE.search(core)):
            body = _hold_formula(core)
        else:
            body = ""
        text = f"{text[:i]}{lead}{before}{body}{after}{text[pos + 1:]}"

    # ② 无标记的裸残片：逐段判断，括号不平衡/像 HTML/含已保护公式就不碰
    def _wrap(m):
        seg = m.group(0)
        # 已经隔离成占位符的公式不能再包一层，否则嵌套占位符泄漏进成品
        # （实测 fid 619 一页把整段英文包成 $..$，正文只剩 U+E000 索引）
        if "\ue000" in seg:
            return seg
        # JSON 的 \uXXXX 转义不是 LaTeX 命令；包成 $..$ 会渲染成乱码 MathML
        # （2026-12-08《胡塞尔 第4卷》第 207 页：527 个 \u、147 个乱码 math）
        if _U_ESCAPE_RE.search(seg):
            return seg
        if _NOT_MATH_RE.search(seg):
            return seg
        if not _STRONG_MATH_RE.search(seg):
            return seg
        if seg.count("{") != seg.count("}"):
            return seg
        lead, before, core, after = _split_math_run(seg)
        if not core or not _STRONG_MATH_RE.search(core):
            return seg
        # 没有 LaTeX 命令、只靠上下标判定的，必须是短且字符集干净的片段
        if (not re.search(r"\\[a-zA-Z]+", core)
                and (len(core) > 60 or not _SHORT_MATH_CHARS_RE.match(core)
                     or not re.search(r"[A-Za-z0-9]", core))):
            return seg
        return f"{lead}{before}{_hold_formula(core)}{after}"

    text = _BARE_MATH_RUN_RE.sub(_wrap, text)
    return release_math_spans(text, kept)



def _strip_latex_residue(s: str) -> str:
    """确定不是公式的 LaTeX 残片清洗（区间外才跑）。

    顺序：先解包 $..$（此时反斜杠还在，能判别数学式），再剥 \\cmd{..} 与裸命令
    ——反过来会先把判别依据吃掉。
    """
    # 下标/上标花括号先展开：X_{k} → X_k。不展开的话 markdown 的 attr_list
    # 扩展会把 {k} 当属性表，渲染出 <em k="k"> 这种非法 XHTML（回归实测）
    s = re.sub(r"([_^])\{([^{}]*)\}", r"\1\2", s)

    def _unmath(m):
        inner = m.group(1)
        # 只有确实像数学式（含反斜杠/花括号/上下标符）才解包 $..$，
        # 普通美元金额（$100）不动
        return inner if re.search(r"[\\{}^_]", inner) else m.group(0)

    s = _MATH_DOLLAR_RE.sub(_unmath, s)
    for _ in range(3):
        new = _LATEX_CMD_BRACE_RE.sub(r"\1", s)
        if new == s:
            break
        s = new
    s = _LATEX_CMD_RE.sub("", s)
    # 命令展开后可能新产生简单花括号（\epsilon_{\text{x}} 剥壳后成 _{x}）——
    # 末尾再展开一次，否则第二遍清洗（adapter+输出层各一遍）结果不一致
    return re.sub(r"([_^])\{([^{}]*)\}", r"\1\2", s)


def _circled_char(num: int) -> str:
    """数字 → 印刷体圈码；超出 ㉟ 用「（N）」兜底（正文里从未出现，仅防御）。"""
    return _CIRCLED_DIGITS[num - 1] if 1 <= num <= len(_CIRCLED_DIGITS) else f"（{num}）"


def revert_undefined_footnote_refs(md: str) -> str:
    """R14：把没有定义的 `[^N]` 还原成印刷体圈码（`①`/`㉑`/`（21）`）。

    只回退、不抽定义。有 `[^N]:` 定义的引用原样保留（将来若真有人喂定义，
    仍能渲染成脚注）；没有定义的一律回退——宁可与纸书一致，也不留
    「[^1]」这种在 markdown 里原样显示的悬空标记。

    幂等：回退后不再含 `[^N]`，二次调用无变化。
    """
    if not md or "[^" not in md:
        return md
    defined = set(_FOOTNOTE_DEF_RE.findall(md))
    if not defined:
        return _FOOTNOTE_REF_RE.sub(
            lambda m: _circled_char(int(m.group(1))), md)
    return _FOOTNOTE_REF_RE.sub(
        lambda m: m.group(0) if m.group(1) in defined
        else _circled_char(int(m.group(1))),
        md)


def strip_repeated_page_headers(md: str) -> str:
    """R15：删跨页重复的书名/刊头/水印行（保留首次出现）+ 装饰页码行。

    只认「间隔均匀」的重复：真正的正文重复（答案键、字段标签）间隔杂乱，
    会被 cv 阈值挡掉。整书行数 <500 时不做（单页清洗没有统计意义）。

    注意：频次阈值随文档长度变化（0.5%），清洗变短后第二遍可能再删掉一批
    页眉——方向永远是「多删页眉」，不会碰正文；实测 583 本只有 1 本在第二遍
    触发（`PPT课件` 水印），第二遍后稳定。
    """
    if not md:
        return md
    md = _PAGE_NUM_RUN_RE.sub("", md)
    lines = md.splitlines()
    drop: set[int] = {
        i for i, ln in enumerate(lines) if _DECO_PAGE_NUM_RE.match(ln.strip())}

    total = sum(1 for ln in lines if ln.strip())
    if total < 500:
        return md if not drop else "\n".join(
            ln for i, ln in enumerate(lines) if i not in drop)

    threshold = max(20, int(total * 0.005))
    positions: dict[str, list[int]] = {}
    for i, ln in enumerate(lines):
        s = ln.strip()
        if (4 <= len(s) <= 40
                and not _PAGE_HEADER_STRUCT_RE.match(s)
                and not _DECO_PAGE_NUM_RE.match(s)):
            positions.setdefault(s, []).append(i)

    for idx in positions.values():
        if len(idx) <= threshold:
            continue
        gaps = [b - a for a, b in zip(idx, idx[1:])]
        med = _median(gaps)
        if med < 20:
            continue
        mad = _median([abs(g - med) for g in gaps])
        if mad / med > 0.15:
            continue
        drop.update(idx[1:])          # 首现保留：多是真书名/章名

    if not drop:
        return md
    return "\n".join(ln for i, ln in enumerate(lines) if i not in drop)


def _split_sentences_by_target(text: str, target: int) -> list[str]:
    """按句末标点切句，累积到 ≥target 字再落段（不是一句一段）。

    单句超过 2000 字（OCR 把分号当逗号印、整段只有一个句号）时，
    再按分号 `；/;` 细分，否则整段无法切开。
    """
    pieces = [p for p in re.split(r"(?<=[。！？!?])", text) if p]
    expanded: list[str] = []
    for piece in pieces:
        if len(piece) > _REFLOW_THRESHOLD:
            expanded.extend(q for q in re.split(r"(?<=[；;])", piece) if q)
        else:
            expanded.append(piece)

    parts: list[str] = []
    buf = ""
    for piece in expanded:
        buf += piece
        if len(buf) >= target:
            parts.append(buf)
            buf = ""
    if buf:
        parts.append(buf)
    return parts


def reflow_long_paragraphs(md: str, *, threshold: int = _REFLOW_THRESHOLD,
                           target: int = _REFLOW_TARGET) -> str:
    """R16：把 OCR 并段的超长行按句号切回段落（存量最长 50764 字）。

    只处理纯中文段落行：含表格管道 / 公式定界符 / Markdown 结构前缀的一律不动；
    没有句末标点的（英文长段落）不动。切不动（单句就超长）也原样保留——幂等。
    """
    if not md:
        return md
    out: list[str] = []
    changed = False
    for line in md.splitlines():
        s = line.strip()
        if (len(s) <= threshold or "|" in s or "$" in s
                or "\ue000" in s            # 公式已被占位符隔离，同样不动
                or _PAGE_HEADER_STRUCT_RE.match(s)
                or not re.search(r"[。！？!?]", s)):
            out.append(line)
            continue
        parts = _split_sentences_by_target(s, target)
        if len(parts) <= 1:
            out.append(line)
            continue
        changed = True
        for j, part in enumerate(parts):
            if j:
                out.append("")
            out.append(part)
    return "\n".join(out) if changed else md


def clean_publish_markdown(md: str) -> str:
    """出版前清洗 OCR/MD 杂字。adapter 入库前 + 输出层兜底共用此函数。

    按 R1-R13 顺序应用（每条都有实测样本支撑）：
      R1 删源文件元数据 JSON 块 + 前导英文说明
      R6 $\textcircled{N}$ → [^N] 脚注引用（**提前**：公式一旦被隔离就看不见它了）
      R0 公式定界 + 整段保护（**必须在 R3/R4/R12 之前**：R4 会把 `$a<b$ 与 $c>d$`
          中间的 `<b$ 与 $c>` 当标签吃掉，R12 会把公式里的 `<` 转义成 `&lt;`）
      R2 删来源链接行（annas.blog.org 等）
      R3 删图片占位符死链 ![](page=N,bbox=[...])
      R3.5 HTML 表格 → markdown 表格（**必须先于 R4**：否则去标签会把整张表
          拍扁成一行几千字，单元格首尾相接完全不可读）
      R3.6 本地引擎的扁平表格方言（`<fcel>`/`<lcel>`/`<nl>`）→ markdown 表格
          （也必须先于 R12 转义，否则只剩 `&lt;fcel&gt;` 可认）
      R4 去块级/内联 HTML 标签留内容（含 sub/sup 等 OCR 常用残片）
      R5 删目录点引线+页码（保留标题）
      R7 删【接上页】/【接下页】
      R8 删孤立页码行
      R14 无定义的 [^N] 回退成印刷体圈码（`①`；有定义则保留为脚注引用）
      R15 删跨页重复的书名/刊头/水印行 + 装饰页码（`· 207 ·`）
      R10 公式区间**外**的 LaTeX 残片清洗（解包会拼出新伪链接，故先于 R9）
      R0' 落定：R4/R10 去掉标签、展开 `^{x}` 后才暴露的公式补一次定界
      R9 伪链接去链接语法留文字（殿后兜 R10 的产物）
      R11 删控制字符
      R12 剥掉白名单外的裸尖括号残片（<d> <sein> 等 OCR 噪声）
      R13 删孤立空标题行（会渲染成空 <h1> 并劈开句子）
      R16 超长行（>2000 字）按句号切回段落（最后做，避免破坏表格/公式）
      最后还原被保护的公式，R14 补跑一次

    幂等：多次调用结果一致（adapter 清一遍、输出层再清一遍不叠加副作用）。
    """
    if not md or not md.strip():
        return md or ""

    # R1 元数据：先删纯英文前导说明行，再删 JSON 块（括号配平，支持嵌套）
    s = _drop_source_meta_lines(md)
    s = _strip_source_meta_json(s)
    # markdown 库会把 ```json 块渲染成 <pre><code>，元数据若已在代码块里，
    # 上面两条已清掉内容，残留空代码块清掉
    s = re.sub(r"```(?:json)?\s*\n\s*\n\s*```", "", s)

    # R6 圈号 → 脚注引用。**提前到公式保护之前**：`$\textcircled{2}$` 也要转成
    # `[^2]`，一旦公式被占位符隔离就再也看不见了。
    s = _LATEX_CIRCLED_RE.sub(r"[^\1]", s)

    # 公式定界 + 整段保护（2026-11-29）。必须早于 R3/R4/R12：
    #   · R4 去标签会把 `$a<b$ 与 $c>d$` 的 `<b$ 与 $c>` 当 HTML 标签吃掉；
    #   · R12 会把公式里的 `<` 转义成 `&lt;`，MathML 收到的是坏 LaTeX；
    #   · R11 会删公式里可能出现的控制字符。
    # 区间外仍照原规则清洗（见 R10）。
    s = delimit_bare_latex(s)
    s, _math_spans = hold_math_spans(s)

    # R2 来源链接
    s = _SOURCE_LINK_RE.sub("", s)

    # R3 图片死链占位符 + markdown 图片引用（**自有引用先摘出**，见 _hold_own_image_refs：
    # 自有的 images/<sha256>.<ext> 是要交付的图片，其余 markdown 图一律当死链删）
    s = _IMG_PLACEHOLDER_RE.sub("", s)
    s, _held_images = _hold_own_image_refs(s)
    # R3.5b/c 云端引擎的裸图片路径与表格占位标记（存量数据也要清，
    # 否则「从缓存重输出」出来的书里仍是一串乱码 hash）
    s = CLOUD_IMG_PATH_RE.sub("", s)
    s = CLOUD_TABLE_MARK_RE.sub("", s)
    s = _release_own_image_refs(s, _held_images)

    # R3.5 HTML 表格 → markdown 表格。必须**先于 R4**：R4 只去标签不留结构，
    # 整张表会被拍扁成一行几千字、单元格首尾相接（2026-10-10 中内科学实测）。
    s = html_table_to_markdown(s)

    # R3.6 本地引擎的扁平表格方言（<fcel>/<lcel>/<nl>）→ markdown 表格。
    # 同样必须先于 R12：转义后再清就只能看到 &lt;fcel&gt; 了（存量页正是这种）。
    s = xiaomi_table_to_markdown(s)

    # R4 HTML 块标签（去标签留内容）
    s = _HTML_BLOCK_TAG_RE.sub("", s)

    # R5 目录点引线：逐行处理，纯噪声行整行删，标题行只删尾巴
    r5_lines: list[str] = []
    for line in s.splitlines():
        stripped = line.strip()
        if _TOC_DOTS_ONLY_LINE_RE.match(stripped):
            continue  # 纯目录噪声行，删
        if _TOC_DOTS_TAIL_RE.search(stripped):
            # 标题 + 点引线页码：删尾巴留标题，保留原行缩进
            tail = _TOC_DOTS_TAIL_RE.search(line).group(0)
            line = line[:line.rfind(tail)].rstrip()
        r5_lines.append(line)
    s = "\n".join(r5_lines)

    # R7 接页标记
    s = _PAGE_CONT_RE.sub("", s)

    # R8 孤立页码行
    s = "\n".join(
        line for line in s.splitlines()
        if not _LONE_PAGE_NUM_RE.match(line.strip())
    )

    # R14 圈码回退：R6 转出的 [^N] 若没有定义行，还原成印刷体圈码。
    # 放在 R10/R9 之前：`[^1]` 紧跟 `(...)` 时会被 R9 当伪链接，回退后就没这问题。
    s = revert_undefined_footnote_refs(s)

    # R15 页眉页脚：跨页重复的书名/刊头/水印 + 装饰页码
    s = strip_repeated_page_headers(s)

    # R10 LaTeX 残片：公式已在入口被隔离，这里只清「确认不是公式」的区间外残片
    s = _strip_latex_residue(s)

    # 「落定」一次：入口那次定界看到的是带 HTML 标签的原文，`a_n <sub>…</sub>`
    # 这类被 _NOT_MATH_RE 挡掉；标签去掉、`^{x}` 展开成 `^x` 之后才暴露的公式
    # 在这里补定界，否则第二遍清洗（adapter + 输出层各一遍）结果不一致。
    s = release_math_spans(s, _math_spans)
    s = delimit_bare_latex(s)
    s, _math_spans = hold_math_spans(s)

    # R9 伪链接：非法/死目标去链接语法留文字。
    # 必须在 R10 之后：LaTeX 解包会把「[6]$(p.139\backslash 165)$」拼成
    # 「[6](p.139 165)」这种带空格 URL 的伪链接（回归实测第1/4辑 RSC-007/020）
    s = _MD_LINK_RE.sub(
        lambda m: m.group(1) if not _md_link_target_ok(m.group(2)) else m.group(0),
        s)

    # R11 控制字符：OCR 源数据偶带 NUL(0x0) 等，是非法 XML 字符
    # （epubcheck RSC-016 实测剑桥欧洲经济史）
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)

    # R12 尖括号残片：白名单外的 <...> 转义成文本（保内容、不丢字）
    s = _escape_stray_brackets(s)

    # R13 孤立空标题行：连同前后空行整块删掉——上下文重新连成一段，
    # 原本被劈开的句子得以还原；漏网的（行首/行尾）再单独删一次
    s = _EMPTY_HEADING_BLOCK_RE.sub("\n", s)
    s = _EMPTY_HEADING_LINE_RE.sub("", s)

    # R16 超长行重排：放最后，表格/公式/结构行都已排除
    s = reflow_long_paragraphs(s)

    # 收尾：压掉清洗产生的连续空行（>2 连续空行压成 2）
    s = re.sub(r"\n{3,}", "\n\n", s)
    # 公式还原放在最后：整条链路（R4/R9/R11/R12/R13）都不能碰公式内容
    s = release_math_spans(s, _math_spans)

    # R14 补跑：首轮被公式占位符隔离的 [^N]（`[^1]` 的 `^1` 会被 R0 的裸公式
    # 定界当成上标，整段换成占位符）到这里才重新可见——不补跑会留悬空引用。
    s = revert_undefined_footnote_refs(s)
    return s.strip() + "\n" if s.strip() else ""


# ── HTML 表格 → Markdown 表格 ──────────────────────────────
# MinerU 云（文档级主引擎）返回的正文里带**完整 HTML 表格**（方剂对照表等）。
# 若直接交给 R4 去标签，整张表会被拍扁成一行几千字、所有单元格首尾相接——
# 内容一个字不丢，但完全不可读（2026-10-10 中内科学实测）。
# 故在剥标签**之前**先把表格转成 markdown 表格：md/txt/EPUB 三处都可读。
_HTML_TABLE_RE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.S | re.I)
_HTML_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_HTML_CELL_RE = re.compile(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", re.S | re.I)
_HTML_TAG_ANY_RE = re.compile(r"<[^>\n]{1,200}>")
# 合并单元格声明；上限是防畸形数据（rowspan="9999"）把网格撑爆内存
_CELL_SPAN_RE = re.compile(r"\b(rowspan|colspan)\s*=\s*[\"']?\s*(\d+)", re.I)
_MAX_ROWSPAN, _MAX_COLSPAN = 64, 32
# 表格规模上限：超过就认输交回原 HTML 走 R4 去标签，别产出几百列的天书
_MAX_TABLE_ROWS, _MAX_TABLE_COLS = 500, 24


def _cell_text(inner: str) -> str:
    """单元格内文本：去标签、还原实体、压空白、竖线转义。"""
    t = _HTML_TAG_ANY_RE.sub("", inner)
    t = _html_unescape(t)
    t = re.sub(r"[\r\n\t]+", " ", t).strip()
    t = re.sub(r"\s{2,}", " ", t)
    return t.replace("|", "\\|")


def _cell_span(attrs: str) -> tuple[int, int]:
    rowspan = colspan = 1
    for name, raw in _CELL_SPAN_RE.findall(attrs or ""):
        try:
            n = int(raw)
        except ValueError:
            continue
        if name.lower() == "rowspan":
            rowspan = max(1, min(n, _MAX_ROWSPAN))
        else:
            colspan = max(1, min(n, _MAX_COLSPAN))
    return rowspan, colspan


def _expand_rows(rows: list[list[tuple[str, int, int]]]) -> list[list[str]]:
    """把带 rowspan/colspan 的单元格展开成矩形网格（markdown 没有合并语法）。

    实测形态（27学霸笔记—中医内科学）：表头「代表方」colspan=2，每章首行的
    「病名/分类」rowspan=8。若按 <td> 出现顺序直接拼接，第 2 行起的「证型」
    会顶到「病名」列上——整张表的列全部左移，读出来的病证对应关系是错的。

    展开口径：
      - rowspan **向下重复**填满：只留首行的话，TXT 这类纯文本格式里后续行
        就丢了所属分类（病名跨 8 行，读者只剩证型，等于内容缺失）；
      - colspan 的值留在起始列、后续列空着：只影响横向排版，不丢归属。
    """
    grid: list[list[str]] = []
    pending: dict[int, tuple[str, int]] = {}  # 列 → (文本, 还需独占的行数)
    for cells in rows:
        row: list[str] = []
        col = 0
        i = 0
        while i < len(cells) or col in pending:
            if col in pending:
                text, left = pending[col]
                row.append(text)
                if left > 1:
                    pending[col] = (text, left - 1)
                else:
                    del pending[col]
                col += 1
                continue
            text, rs, cs = cells[i]
            i += 1
            row.append(text)
            if rs > 1:
                pending[col] = (text, rs - 1)
            col += 1
            for _ in range(cs - 1):
                row.append("")
                col += 1
        # 右侧还有跨行格子没走到（本行更短）：补空位并递减，保住矩形
        for c in sorted(pending):
            if c >= len(row):
                row.extend([""] * (c - len(row) + 1))
                text, left = pending[c]
                row[c] = text
                if left > 1:
                    pending[c] = (text, left - 1)
                else:
                    del pending[c]
        grid.append(row)
    return grid


def html_table_to_markdown(s: str) -> str:
    """把 HTML 表格转成 markdown 表格；非表格内容原样透传。

    rowspan/colspan 按 _expand_rows 展开成矩形（markdown 无合并语法）：
    内容仍然一行一行可读、列位置与表头对齐，远好过被拍扁成一行。
    结构太怪（列数<2、规模超限）的表格原样返回，交给后续去标签流程。
    """
    if not s or "<table" not in s.lower():
        return s

    def _one(match: "re.Match[str]") -> str:
        body = match.group(1)
        rows: list[list[tuple[str, int, int]]] = []
        for tr in _HTML_TR_RE.finditer(body):
            cells = [
                (_cell_text(m.group(2)), *_cell_span(m.group(1)))
                for m in _HTML_CELL_RE.finditer(tr.group(1))
            ]
            # 整行全空才丢（空单元格要保留占位，否则该行后面所有列左移错位）
            if any(c[0] for c in cells):
                rows.append(cells)
        if not rows or len(rows) > _MAX_TABLE_ROWS:
            return match.group(0)
        grid = _expand_rows(rows)
        width = max(len(r) for r in grid)
        if width < 2 or width > _MAX_TABLE_COLS:
            return match.group(0)
        grid = [r + [""] * (width - len(r)) for r in grid]
        out = ["| " + " | ".join(grid[0]) + " |",
               "|" + "|".join([" --- "] * width) + "|"]
        out += ["| " + " | ".join(r) + " |" for r in grid[1:]]
        # 前后强制换行：表格常紧贴在正文/图片路径后面（实测 MinerU 的
        # `images/xxx.jpg<table>…`），不换行会让表头粘在上一段末尾。
        return "\n" + "\n".join(out) + "\n"

    return _HTML_TABLE_RE.sub(_one, s)


# ── R3.6 本地 VL 引擎（Xiaomi-OCR-0）的表格方言 ──
# 它不是 markdown 表格也不是 HTML 表格，而是一串**扁平标记**：`<fcel>` 起一个
# 单元格（filled cell）、`<lcel>`/`<ucel>`/`<ecel>` 是空单元格占位、`<nl>` 是行结束。
# 实测 27学霸笔记（中医基础理论 112 页 / 方剂学 160 页）本地兜底页整页如此：
# `&lt;fcel&gt;基本概念&lt;fcel&gt;阴阳的特性&lt;fcel&gt;…&lt;lcel&gt;&lt;nl&gt;`。
# 不清的话：MD 里原样印 `&lt;fcel&gt;`（一串实体码），TXT 里还原成 `<fcel>`——
# 比乱码还难读，而这几页恰恰又是 MinerU 没返回、本地兜底接手的那部分。
#
# 空单元格三种标记的**精确语义未见于文档**，按实测位置全部当「空单元格占位」：
# 即使判读有偏，代价也只是某行多一两个空格列（行尾空列会被裁掉），不会丢字。
#
# 处理目标与 R3.5 一致：**统一成 markdown 表格**（MinerU 的 HTML 表格也走这条
# 出口），这样一本书里两种引擎的页面排版风格才对得上。
#
# 两种形态都要认：adapter 现场清洗时是字面 `<fcel>`；而**存量页**在 R12 转义后
# 落库成 `&lt;fcel&gt;`，之后「从缓存重输出」只能见到转义形态。
_XIAOMI_TABLE_TOKEN_RE = re.compile(
    r"(?:&lt;|<)/?(fcel|lcel|ucel|ecel|nl)(?:&gt;|>)", re.IGNORECASE)
_XIAOMI_EMPTY_CELL_TOKENS = frozenset(("lcel", "ucel", "ecel"))


def xiaomi_table_to_markdown(s: str) -> str:
    """本地引擎的扁平表格方言 → markdown 表格；无标记时原样返回。幂等。

    `fcel` = 新单元格开始，`lcel/ucel/ecel` = 空单元格占位（保留占位以免后续列
    左移），`nl` = 换行/行结束。行内不足的列补空、整行全空丢弃；列数 <2 或规模
    超限时退回纯文本行（不假装成表格）。
    """
    if not s or not _XIAOMI_TABLE_TOKEN_RE.search(s):
        return s

    out: list[str] = []
    rows: list[list[str]] = []

    def _flush() -> None:
        nonlocal rows
        if not rows:
            return
        grid = [r for r in rows if any(c.strip() for c in r)]
        width = max((len(r) for r in grid), default=0)
        if grid and 2 <= width <= _MAX_TABLE_COLS and len(grid) <= _MAX_TABLE_ROWS:
            grid = [r + [""] * (width - len(r)) for r in grid]
            block = ["| " + " | ".join(grid[0]) + " |",
                     "|" + "|".join([" --- "] * width) + "|"]
            block += ["| " + " | ".join(r) + " |" for r in grid[1:]]
            out.append("\n".join(block))
        else:
            # 单列/超限：按纯文本一行一行放回，别把正文塞进假表格
            out.extend(" ".join(c for c in r if c.strip()) for r in grid)
        rows = []

    def _close_row(row: list[str]) -> None:
        while row and row[-1] == "":
            row.pop()          # 行尾空占位去掉（否则每行都多一列）
        if row:
            rows.append(row)

    for line in s.splitlines():
        if not _XIAOMI_TABLE_TOKEN_RE.search(line):
            _flush()
            out.append(line)
            continue
        row: list[str] = []
        buf: list[str] = []
        pos = 0
        for m in _XIAOMI_TABLE_TOKEN_RE.finditer(line):
            buf.append(line[pos:m.start()])
            pos = m.end()
            tok = m.group(1).lower()
            if tok == "nl":
                cell = "".join(buf).strip()
                buf = []
                if cell or row:
                    row.append(cell)
                _close_row(row)
                row = []
                continue
            cell = "".join(buf).strip()
            buf = []
            if cell or row:    # 行首的空单元格是标记自带的前导分隔，丢掉
                row.append(cell)
            if tok in _XIAOMI_EMPTY_CELL_TOKENS:
                row.append("")
        tail = "".join(buf).strip()
        if tail:
            row.append(tail)
        _close_row(row)
    _flush()
    return "\n".join(out)


# ── TXT 输出专用：纯文本去语法 ──
_TXT_IMG_RE = re.compile(r"!\[([^\]]*)\]\([^)\n]*\)")                     # ![alt](目标) → alt
_TXT_HTML_TAG_RE = re.compile(r"<[^>\n]{1,80}>")                          # <a id=…></a> 等行内标签
_TXT_CODE_FENCE_RE = re.compile(r"^```[^\n]*$", re.M)                     # 代码围栏行


def strip_markdown(md: str) -> str:
    """出版级 markdown → 纯文本（TXT 输出专用）。

    与 clean_publish_markdown 分工不同：这里只去 markdown 语法、不动正文——
    标题还原成纯文本行、链接/图片/行内样式去语法留文字、引用块去掉 >、
    分隔线与代码围栏整行去掉；列表与表格原样保留（纯文本仍可读）。
    输入约定是 clean_publish_markdown 产物（T6 唯一出出口），因此不处理
    元数据/点引线/LaTeX 残片等脏源。幂等。
    """
    if not md or not md.strip():
        return ""
    s = md
    # 图片先于链接：![alt](url) 里的 [alt](url) 会被链接规则剥掉 ! 前缀
    s = _TXT_IMG_RE.sub(lambda m: m.group(1) or "", s)
    s = _MD_LINK_RE.sub(lambda m: m.group(1), s)
    s = _TXT_HTML_TAG_RE.sub("", s)
    s = _TXT_CODE_FENCE_RE.sub("", s)
    s = re.sub(r"(?m)^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$", "", s)          # 分隔线
    s = re.sub(r"(?m)^#{1,6}\s+(.+?)\s*$", r"\1", s)                        # ATX 标题
    s = re.sub(r"(?m)^[ \t]*>+\s?", "", s)                                  # 引用块（含识别失败⚠块）
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)                                  # **加粗**
    s = re.sub(r"(?<!\*)\*([^*\n]{1,80})\*(?!\*)", r"\1", s)                # *斜体*（不碰 ** ）
    s = re.sub(r"`([^`\n]{1,120})`", r"\1", s)                              # `行内代码`
    s = re.sub(r"\n{3,}", "\n\n", s)
    # 实体还原：R12 转义过的尖括号片段在纯文本里要还原成字符（&lt;x&gt; → <x>）
    s = _html_unescape(s)
    return s.strip() + "\n" if s.strip() else ""


def _merge_cross_page_paragraphs(page_blocks: list[dict]) -> list[dict]:
    """合并跨页断句：上页末段与下页首段若属同段则连起来。

    判定（保守，宁可不合并）：
    - 上页末段不以句末标点 [。！？…」』）)】"'」] 结尾
    - 下页首段不以结构标题/列表/引用/表格/页码噪声开头
    - 下页首段不像新句开头（大写字母或中文句号后起句）
    - 错误页不参与合并（保留为独立引用块）

    合并方式：单 \\n 连接（markdown 同段软换行），避免被切成两段。
    返回新的 page_blocks 列表（不就地改原列表）。
    """
    if len(page_blocks) < 2:
        return list(page_blocks)

    blocks = [dict(b) for b in page_blocks]  # 浅拷贝，不改原数据
    for i in range(len(blocks) - 1):
        cur = blocks[i]
        nxt = blocks[i + 1]
        if cur.get("is_error") or nxt.get("is_error"):
            continue
        cur_content = (cur.get("content") or "").strip()
        nxt_content = (nxt.get("content") or "").strip()
        if not cur_content or not nxt_content:
            continue

        # 上页末段：取最后一个非空段
        cur_paras = [p for p in cur_content.split("\n\n") if p.strip()]
        if not cur_paras:
            continue
        last_para = cur_paras[-1].strip()
        # 整页是目录页 → 不合并（目录页与正文不连排）。宽松判定与
        # evidence 证据收集共用同一口径（v2 单点定义，旧 is_toc_page 已删）
        if is_toc_page_loose(cur_content):
            continue
        # 句末标点结尾 → 不合并
        if _SENT_END_RE.search(last_para):
            continue
        # 上页末段末行是目录条目（含点引线）→ 不合并（目录页与正文不连排）
        last_line = last_para.split("\n")[-1].strip()
        if _TOC_DOT_LINE_RE.match(last_line) or _TOC_DOTS_ONLY_LINE_RE.match(last_line):
            continue

        # 下页首段
        nxt_paras = [p for p in nxt_content.split("\n\n") if p.strip()]
        if not nxt_paras:
            continue
        first_para = nxt_paras[0].strip()
        first_line = first_para.split("\n", 1)[0].strip()
        # 下页首段以结构标题/列表/引用/表格/页码噪声开头 → 不合并
        if (first_line.startswith("#")
                or first_line.startswith("-")
                or first_line.startswith(">")
                or first_line.startswith("|")
                or first_line.startswith("<")
                or first_line.startswith("!")):
            continue
        if _PAGE_NOISE_RE.match(first_line):
            continue
        # 大写字母/数字起句（可能是新章节标题或英文新句）→ 保守不合并
        if re.match(r"^[A-Z0-9]", first_line):
            continue

        # 合并：上页末段与下页首段用单 \n 连接（同段软换行）
        merged_last = last_para + "\n" + first_para
        cur_paras[-1] = merged_last
        blocks[i]["content"] = "\n\n".join(cur_paras)
        # 下页去掉已合并的首段
        if len(nxt_paras) > 1:
            blocks[i + 1]["content"] = "\n\n".join(nxt_paras[1:])
        else:
            blocks[i + 1]["content"] = ""
    return blocks
