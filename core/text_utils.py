"""
文本工具
负责：OCR文本后处理、标题/书签结构整理、token估算。

标题策略（单通道，避免多处互相覆盖）：
1. 行级：只认结构词（第X章/节、一、序言…），不靠「字号大」「数字开头」
2. 文档级：优先从「目录」页抽权威大纲；再与正文匹配
3. 清洗：假标题打回正文；真标题加锚点；文首生成书签 TOC（不用「第N页」）
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable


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
_TOC_SIMPLE_RE = re.compile(
    r"^(?P<title>(?:第[零一二三四五六七八九十百千〇两0-9]+[章节篇部回卷集].{0,40}"
    r"|[（(]?[零一二三四五六七八九十]+[)）]?[、．.].{0,40}"
    r"|Chapter\s+\S+.{0,40}))"
    r"[\s\u3000]+(?P<page>\d{1,4})\s*$",
    re.I,
)
_TOC_HEADER_RE = re.compile(r"^(?:目\s*录|目录|CONTENTS)\s*$", re.I)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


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


def parse_toc_entries(text: str) -> list[dict]:
    """从一段文本中解析目录条目。返回 [{title, level, page?}, ...]。"""
    if not text:
        return []
    entries: list[dict] = []
    in_toc = False
    blank_streak = 0

    for raw_line in text.splitlines():
        line = _HTML_TAG_RE.sub("", raw_line).strip()
        line = line.strip("# ").strip()
        if not line:
            blank_streak += 1
            if in_toc and blank_streak >= 4 and entries:
                break
            continue
        blank_streak = 0

        if _TOC_HEADER_RE.match(line):
            in_toc = True
            continue

        # 未遇到「目录」头时，也允许连续 TOC 样式行（有的书目录无标题）
        m = _TOC_DOT_LINE_RE.match(line) or _TOC_SIMPLE_RE.match(line)
        if m:
            title = m.group("title").strip(" .·…．。\t")
            page_s = m.group("page")
            if not title or _looks_like_body_sentence(title):
                continue
            is_h, level = classify_heading(title)
            if not is_h:
                # 目录里常见「章名」无「第」字，放宽：短标题 + 有页码
                if len(title) <= 36 and not re.search(r"[。；]", title):
                    level = 2
                else:
                    continue
            try:
                page = int(page_s)
            except ValueError:
                page = None
            entries.append({"title": title, "level": level, "page": page})
            in_toc = True
            continue

        # 目录区内的结构标题行（无页码）
        if in_toc:
            is_h, level = classify_heading(line)
            if is_h:
                entries.append({"title": line, "level": level, "page": None})
            elif entries and len(line) > 40:
                # 离开目录区
                break

    # 去重保序
    seen = set()
    out = []
    for e in entries:
        key = _normalize_title(e["title"])
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def extract_outline_from_pages(page_texts: Iterable[str], *, max_scan_pages: int = 40) -> list[dict]:
    """从前部页面扫描目录，得到权威大纲。"""
    chunks: list[str] = []
    for i, t in enumerate(page_texts):
        if i >= max_scan_pages:
            break
        if t and t.strip():
            chunks.append(t)
    if not chunks:
        return []

    # 优先找含「目录」的连续块
    joined_early = "\n".join(chunks[: min(25, len(chunks))])
    entries = parse_toc_entries(joined_early)
    if len(entries) >= 3:
        return entries

    # 回退：逐页解析取最长
    best: list[dict] = []
    for t in chunks[:max_scan_pages]:
        cur = parse_toc_entries(t)
        if len(cur) > len(best):
            best = cur
    return best if len(best) >= 3 else []


def sanitize_markdown_headings(text: str, keep_norms: set[str] | None = None) -> str:
    """把假标题打回正文；真标题保留并规范层级。

    keep_norms: 目录大纲命中的标题归一化集合，允许非结构词章名保留。
    """
    if not text:
        return text
    keep_norms = keep_norms or set()
    out_lines: list[str] = []
    for line in text.splitlines():
        m = _MD_HEADING_RE.match(line.strip())
        if not m:
            out_lines.append(line)
            continue
        title = m.group(2).strip()
        if _PAGE_NOISE_RE.match(title) or _looks_like_body_sentence(title):
            out_lines.append(title)
            continue
        is_h, level = classify_heading(title)
        norm = _normalize_title(title)
        if is_h:
            out_lines.append(f"{'#' * level} {title}")
        elif norm and norm in keep_norms:
            # 大纲权威标题：即使不像「第X章」也保留
            out_lines.append(f"## {title}")
        else:
            # 假标题 → 普通段落
            out_lines.append(title)
    return "\n".join(out_lines)


def _is_toc_listing_line(line: str) -> bool:
    """目录里的「标题 …… 12」列表行：不当正文标题，避免书签重复。"""
    s = (line or "").strip()
    if not s:
        return False
    return bool(_TOC_DOT_LINE_RE.match(s) or _TOC_SIMPLE_RE.match(s))


def _promote_structural_lines(text: str) -> str:
    """把正文里的结构行提升为标题（仅严格模式）。"""
    if not text:
        return text
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("<"):
            out.append(line)
            continue
        # 跳过图片/表格/目录列表行
        if stripped.startswith("!") or stripped.startswith("|") or stripped.startswith("<table"):
            out.append(line)
            continue
        if _is_toc_listing_line(stripped):
            out.append(line)
            continue
        is_h, level = classify_heading(stripped)
        if is_h:
            out.append(f"{'#' * level} {stripped}")
        else:
            out.append(line)
    return "\n".join(out)


def _match_outline_title(line: str, outline_norms: dict[str, dict]) -> dict | None:
    norm = _normalize_title(line)
    if not norm:
        return None
    if norm in outline_norms:
        return outline_norms[norm]
    # 前缀/包含匹配（OCR 缺字）
    for key, ent in outline_norms.items():
        if len(key) < 4:
            continue
        if key in norm or norm in key:
            if abs(len(key) - len(norm)) <= max(6, len(key) // 3):
                return ent
    return None


def _clean_toc_title(title: str) -> str:
    """清理目录条目标题：去开头序号、去点引线+页码尾巴，保留原样格式。

    目录条目常是「1. 黑格尔与古代哲学家的辩证法... ( 1 )」：
    - 去开头序号「1. 」（正文标题通常无序号）
    - 去点引线「... ( 1 )」尾巴（保留标题本体）
    """
    s = (title or "").strip().strip("#").strip()
    s = re.sub(r"^\d{1,2}[\.、．]\s*", "", s)
    s = re.sub(r"^[（(][零一二三四五六七八九十百]+[)）]\s*", "", s)
    s = re.sub(r"^[零一二三四五六七八九十百]+[、．.]\s*", "", s)
    # 点引线+页码尾巴：「... ( 1 )」「…… 12」「··· 28」
    s = re.sub(r"[\.·…．。…]{2,}.*$", "", s)
    s = re.sub(r"\s*[（(]?\s*\d{1,4}\s*[)）]?\s*$", "", s)
    return s.strip()


def apply_outline_promotion(text: str, outline: list[dict]) -> str:
    """用权威大纲把正文匹配行升为标题；未匹配的假标题已在 sanitize 去掉。"""
    if not text or not outline:
        return text
    norms = {_normalize_title(e["title"]): e for e in outline if e.get("title")}
    out: list[str] = []
    for line in text.splitlines():
        stripped = _HTML_TAG_RE.sub("", line).strip()
        plain = stripped.lstrip("# ").strip() if stripped.startswith("#") else stripped
        if not plain or plain.startswith("!") or plain.startswith("<"):
            out.append(line)
            continue
        # 目录列表行本身不升格，否则书签会和正文章名重复
        if _is_toc_listing_line(plain):
            out.append(line)
            continue
        ent = _match_outline_title(plain, norms)
        if ent:
            level = int(ent.get("level") or 2)
            level = max(1, min(3, level))
            # 写回用「清理后的标题」：目录条目常带序号/点引线页码
            # （「1. 黑格尔…... ( 1 )」），正文标题本身更干净，避免污染。
            clean_title = _clean_toc_title(ent["title"])
            out.append(f"{'#' * level} {clean_title}")
        else:
            out.append(line)
    return "\n".join(out)


def inject_heading_anchors_and_toc(text: str) -> tuple[str, list[dict]]:
    """给标题加锚点，并生成文首书签 TOC。返回 (新文本, 大纲条目)。

    同名标题只保留第一次出现（书签去重，避免目录页+正文互顶）。
    """
    if not text or not text.strip():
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
            body_lines.append(title)
            continue
        # 目录本身不当成书签目标重复出现
        if _TOC_HEADER_RE.match(title):
            body_lines.append(line)
            continue

        norm = _normalize_title(title)
        # 已出现过：正文保留标题样式，但书签不重复；锚点指向首次
        if norm and norm in seen_norms:
            first = seen_norms[norm]
            # 若本次标题更完整，升级书签名（仍指向首次锚点）
            if len(title) > len(first["title"]):
                first["title"] = title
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
    for item in outline:
        indent = "  " * max(0, item["level"] - 1)
        toc_lines.append(f"{indent}- [{item['title']}](#{item['slug']})")
    toc_lines.append("")
    toc_lines.append("---")
    toc_lines.append("")

    return "\n".join(toc_lines + body_lines).strip() + "\n", outline


def structure_document_markdown(page_blocks: list[dict]) -> tuple[str, list[dict]]:
    """整份文档一次成型：清洗 → 目录大纲 → 提升标题 → 书签 TOC。

    page_blocks: [{page_num, content, is_error?}, ...] 按页序。
    返回 (完整 markdown, 大纲)。
    """
    if not page_blocks:
        return "", []

    # 1) 逐页清洗 + 结构提升（页内不写书签，避免和全局打架）
    cleaned_pages: list[str] = []
    for block in page_blocks:
        content = (block.get("content") or "").strip()
        if block.get("is_error"):
            pn = block.get("page_num", "?")
            cleaned_pages.append(f"> ⚠️ 识别失败（页 {pn}）：{content}")
            continue
        if not content:
            cleaned_pages.append("")
            continue
        content = sanitize_markdown_headings(content)
        content = _promote_structural_lines(content)
        cleaned_pages.append(content)

    # 2) 目录优先大纲
    outline = extract_outline_from_pages(cleaned_pages)

    # 3) 用大纲对齐正文；无大纲则仅保留严格结构标题
    keep_norms = {_normalize_title(e["title"]) for e in outline if e.get("title")}
    aligned: list[str] = []
    for content in cleaned_pages:
        if not content:
            aligned.append("")
            continue
        if outline:
            content = apply_outline_promotion(content, outline)
            # 只清假标题；大纲命中的章名予以保留（避免两套规则互掐）
            content = sanitize_markdown_headings(content, keep_norms=keep_norms)
        # 出版清洗：去元数据/死链/点引线/圈号（outline 已抽完，删点引线无妨）
        content = clean_publish_markdown(content)
        aligned.append(content)

    # 4) 拼装：页锚点仅作内部定位，不进书签名
    body_parts: list[str] = []
    for block, content in zip(page_blocks, aligned):
        pn = block.get("page_num", 0)
        if not content:
            continue
        body_parts.append(f'<a id="p{pn}"></a>\n\n{content}')

    body = "\n\n".join(body_parts).strip()
    if not body:
        return "", []

    # 5) 注入书签 TOC（标题锚点，不是第N页）
    final_md, final_outline = inject_heading_anchors_and_toc(body)
    return final_md, final_outline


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
# 前导可能有英文说明（如 "Some stats ..."），整段一并删
_SOURCE_META_JSON_RE = re.compile(
    r"\{[^{}]*\"(?:filename|md5|sha1|sha256|zip_password|crc32)\"[^{}]*\}",
    re.S,
)
# 元数据块前的英文说明行（attachments. Some stats ... 这类）
_SOURCE_META_LEAD_RE = re.compile(
    r"[^\n]*\b(?:attachments?|stats|metadata|file info)\b[^\n]*\n",
    re.I,
)
# R2 来源链接行（annas.blog.org / duxu-exclusive 等）
_SOURCE_LINK_RE = re.compile(
    r"^[^\n]*\b(?:annas\.blog\.org|duxu-exclusive\.html|z-lib\.sk|1lib\.sk|z-lib\.org|libgen)[^\n]*$",
    re.I | re.M,
)
# R3 图片占位符/死链：![](page=N,bbox=[...]) 及一切 markdown 图片引用
# （OCR 残留的 ![](images/xxx.jpg) 指向不存在的本地资源，epubcheck RSC-007 实测）
_IMG_PLACEHOLDER_RE = re.compile(r"!\[\]\(page=[^\)]*\)")
_ANY_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
# R4 HTML 标签：<div ...>...</div> 等 —— 去标签留内容（成对块级标签）。
# 含表格族/img/a：OCR 残片里的 <a href="p1">、<img width>、<caption> 等错位标签
# 会让 epubcheck RSC-005/007 报错（K3 温病学/回归实跑踩过）
_HTML_BLOCK_TAG_RE = re.compile(
    r"</?(?:div|span|p|center|font|b|i|strong|em|a"
    r"|table|thead|tbody|tfoot|caption|tr|td|th|img|figure|figcaption)\b[^>]*>")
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
_LATEX_CIRCLED_RE = re.compile(r"\$\s*\^?\{?\\textcircled\{(\d+)\}\}?\s*\$")
# R7 接页标记
_PAGE_CONT_RE = re.compile(r"【接上页】|【接下页】")
# R8 孤立页码行（纯数字 / 「— 057 —」 这类）
_LONE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:—\s*\d{1,4}\s*—|\d{1,4})\s*$"
)
# R9 伪链接：OCR 引注把「（见 p.159）」识别成 [text](p.159) 这类 markdown 链接，
# 渲染成非法/死 URL（epubcheck RSC-020/RSC-007 实测）。去链接语法、保留文字。
_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,80})\]\(([^)\n]{1,120})\)")
# 合法链接目标：锚点 / 绝对 URL / 带常见文件扩展名的相对路径
_LINK_TARGET_OK_RE = re.compile(
    r"\.(?:html?|xhtml|css|png|jpe?g|gif|svg|webp|md|pdf|epub|txt)$", re.I)


def _md_link_target_ok(url: str) -> bool:
    u = url.strip()
    if not u:
        return False
    if u.startswith(("#", "http://", "https://", "mailto:", "/")):
        return True
    # 相对资源必须有文件扩展名——「p.159」「p. XVII」「见附录」都不是链接
    return bool(_LINK_TARGET_OK_RE.search(u))


# R10 LaTeX 数学残片：\mathrm{Z} → Z、\dot{x} → x、$...$（数学式）→ 内容。
# 学术书 OCR 常带 LaTeX，渲染后 \mathrm 会变成非法 XHTML 属性（epubcheck RSC-005 实测）
_LATEX_CMD_BRACE_RE = re.compile(r"\\[a-zA-Z]+\{([^{}]*)\}")
_LATEX_CMD_RE = re.compile(r"\\[a-zA-Z]+")
_MATH_DOLLAR_RE = re.compile(r"\$([^$\n]{1,120})\$")


def _strip_latex(s: str) -> str:
    """LaTeX 残片清洗（须在 R6 圈号转换之后跑，别抢 \\textcircled 的活）。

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


def clean_publish_markdown(md: str) -> str:
    """出版前清洗 OCR/MD 杂字。adapter 入库前 + 输出层兜底共用此函数。

    按 R1-R11 顺序应用（每条都有实测样本支撑）：
      R1 删源文件元数据 JSON 块 + 前导英文说明
      R2 删来源链接行（annas.blog.org 等）
      R3 删图片占位符死链 ![](page=N,bbox=[...])
      R4 去块级 HTML 标签留内容
      R5 删目录点引线+页码（保留标题）
      R6 $\textcircled{N}$ → [^N] 脚注引用
      R7 删【接上页】/【接下页】
      R8 删孤立页码行
      R10 LaTeX 残片清洗（先于 R9：解包会拼出新伪链接）
      R9 伪链接去链接语法留文字（殿后兜 R10 的产物）
      R11 删控制字符

    幂等：多次调用结果一致（adapter 清一遍、输出层再清一遍不叠加副作用）。
    """
    if not md or not md.strip():
        return md or ""

    # R1 元数据：先删前导英文说明，再删 JSON 块（JSON 内含转义引号也覆盖）
    s = _SOURCE_META_LEAD_RE.sub("", md)
    s = _SOURCE_META_JSON_RE.sub("", s)
    # markdown 库会把 ```json 块渲染成 <pre><code>，元数据若已在代码块里，
    # 上面两条已清掉内容，残留空代码块清掉
    s = re.sub(r"```(?:json)?\s*\n\s*\n\s*```", "", s)

    # R2 来源链接
    s = _SOURCE_LINK_RE.sub("", s)

    # R3 图片死链占位符 + 一切 markdown 图片引用（EPUB 不内嵌图片，全是死链）
    s = _IMG_PLACEHOLDER_RE.sub("", s)
    s = _ANY_MD_IMG_RE.sub("", s)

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

    # R6 LaTeX 圈号 → 脚注引用
    s = _LATEX_CIRCLED_RE.sub(r"[^\1]", s)

    # R7 接页标记
    s = _PAGE_CONT_RE.sub("", s)

    # R8 孤立页码行
    s = "\n".join(
        line for line in s.splitlines()
        if not _LONE_PAGE_NUM_RE.match(line.strip())
    )

    # R10 LaTeX 残片（在 R6 之后，避免抢 \textcircled）
    s = _strip_latex(s)

    # R9 伪链接：非法/死目标去链接语法留文字。
    # 必须在 R10 之后：LaTeX 解包会把「[6]$(p.139\backslash 165)$」拼成
    # 「[6](p.139 165)」这种带空格 URL 的伪链接（回归实测第1/4辑 RSC-007/020）
    s = _MD_LINK_RE.sub(
        lambda m: m.group(1) if not _md_link_target_ok(m.group(2)) else m.group(0),
        s)

    # R11 控制字符：OCR 源数据偶带 NUL(0x0) 等，是非法 XML 字符
    # （epubcheck RSC-016 实测剑桥欧洲经济史）
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)

    # 收尾：压掉清洗产生的连续空行（>2 连续空行压成 2）
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip() + "\n" if s.strip() else ""


# 目录页判据：点引线行或「章名+页码」行达到阈值即认作目录页
_TOC_LINE_COUNT_RE = re.compile(
    r"[·\.…．。]{2,}\s*\d{1,4}\s*$"
)
# GLM 结构化目录页：`# 第X章` / `## 第X节` 标题行（可带 markdown 前缀或页码尾巴）
_STRUCT_HEADING_LINE_RE = re.compile(
    r"^#{1,6}\s*第[零一二三四五六七八九十百千〇两0-9]+\s*[章篇部回卷集节]\b"
)


def is_toc_page(content: str, *, merged_lines: bool = False) -> bool:
    """判断一页是否为目录页。

    判据（任一即可）：
    - 页内点引线行（··· / ... + 页码）≥3 条
    - 目录标题行（「目录」/「CONTENTS」）存在且有点引线行 ≥1 条
    - 目录标题行存在且页内「第X章/第X节」结构标题行 ≥3 条
      （GLM 结构化目录页：无点引线，`## 目 录` 头 + 连续 `# 第X章`/`## 第X节`）
    - 目录标题行存在且整页几乎无长句、短条目行多（梅洛「序 001」连排格式）

    无目录头的目录续页（整页短条目、无长句）按 merged_lines 区分：
    - merged_lines=True：GLM 等会把正文合并成长段的引擎——正文页必有
      >60 字长行，整页全短行只能是目录/列表页，直接成立；
    - merged_lines=False：pdf_text 直通 / paddle / rapid / 纯文本文件等
      保留印刷断行的来源——正文页同样满足「短行≥10 且长句==0」，
      必须再有条目形证据：过半短行以页码收尾（或点引线/「N/N」数字对）。
      否则整本书正文会被误判成目录页、在 EPUB 切章时整本剔除——
      实测：同志与情人 305 页误杀 268 页、罗莎·卢森堡全集一卷 834 页
      误杀 789 页、伽达默尔著作集第8卷 600+ 页误杀，EPUB 只剩 1 章空壳。

    目录页正文不进 _split_chapters，但其结构仍供 extract_outline_from_pages 抽大纲。
    """
    if not content or not content.strip():
        return False
    lines = content.splitlines()
    dot_count = sum(1 for ln in lines if _TOC_LINE_COUNT_RE.search(ln.strip()))
    if dot_count >= 3:
        return True
    # 目录头（兼容 GLM 输出带 markdown 前缀：`## 目 录`；OCR 丢字 `## 目`）
    def _has_header(ln: str) -> bool:
        s = ln.strip().strip("# ").strip()
        if _TOC_HEADER_RE.match(s):
            return True
        # OCR 丢「录」：「目」单独成行且是页内短行（排除正文里的「目的」等）
        if re.fullmatch(r"目", s):
            return True
        return False
    has_header = any(_has_header(ln) for ln in lines)
    # 目录页特征：整页几乎无长正文句（目录页全是短条目行）+ 短条目行多。
    # 有目录头时短行≥5 即可（梅洛-庞蒂 p24「序 001」连排格式只有 9 行短条目），
    # 且可容忍 1 条长行（作者名/丛书名）。
    long_sentence = sum(1 for ln in lines if len(ln.strip()) > 60)
    short_lines = sum(1 for ln in lines if 1 <= len(ln.strip()) <= 40)
    if has_header and dot_count >= 1:
        return True
    # GLM 结构化目录页：目录头 + ≥3 个「第X章/节」标题行（无点引线）
    if has_header:
        struct_count = sum(
            1 for ln in lines
            if _STRUCT_HEADING_LINE_RE.match(ln.strip())
        )
        if struct_count >= 3:
            return True
        # 目录头页：整页短条目、几乎无长句
        if long_sentence <= 1 and short_lines >= 5:
            return True
    # 目录续页（多页目录后续页）：无目录头、无点引线、无「第X章」字眼
    # （金匮「脏腑经络先后病脉证第」、伤寒「伤寒卒病论集(原序)」），
    # 但整页是短条目行（无长句）—— 目录页特征
    if not has_header and long_sentence == 0 and short_lines >= 8:
        if merged_lines and short_lines >= 10:
            return True
        # 断行来源（pdf_text/paddle/rapid/文本文件）：须有条目形证据——
        # 过半短行以页码收尾，或点引线/「N/N」数字对（福柯 p8 目录头丢失页）
        page_tail = sum(1 for ln in lines if re.search(r"\d{1,4}\s*$", ln.strip()))
        slash_num = sum(1 for ln in lines if re.search(r"\d{1,4}\s*/\s*\d{1,4}", ln.strip()))
        entry_like = max(page_tail, slash_num * 2) + dot_count
        if entry_like >= max(3, short_lines // 2):
            return True
    return False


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
        # 整页是目录页（结构化标题/点引线）→ 不合并（目录页与正文不连排，
        # GLM 目录页无点引线，仅靠 is_toc_page 判定；engine 缺省按断行来源
        # 走严格判据，宁可少合并也不错并正文）
        if is_toc_page(cur_content, merged_lines=(cur.get("engine") == "glm")):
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
