"""
T6 渲染：MD（结构化目录 + 页码锚点 + front matter）+ TXT（纯文本）

设计约束（.zcode/plans/v2-refactor-final.md T6 / 2026-12-10 S9 体例重构）：
- clean_publish_markdown 是唯一出出口（每章一次，幂等）
- 章标题按 level 转 #/##/###；整本一章时用书名
- 目录由结构化 chapters 直接生成，不再扫全文猜标题（零孤儿锚点/零显示名改写）
- 章节 ID 稳定为 ch-NNN，章内小节 ch-NNN-MMM；页码锚点 <!-- page:N -->
- EPUB 生成已于 2026-12-10 下线（改由外部 agent 基于 MD 制作精排电子书）
"""

from __future__ import annotations

import logging
import re

from core.text_utils import (
    _TOC_MAX_ITEMS,
    anchor_chapter_sections,
    clean_publish_markdown,
    strip_markdown,
)

logger = logging.getLogger(__name__)

_TOC_LINK_RE = re.compile(r"\]\(#([^)]+)\)")
_ANCHOR_ID_RE = re.compile(r'<a id="([^"]+)"></a>')


def _yaml_scalar(value) -> str:
    """YAML 标量：字符串一律双引号（转义反斜杠/引号/换行），整数裸写。

    抽不到的元数据由调用方传空字符串——front matter 不写 null，避免 agent
    在「缺失」与「字面量 null」之间产生解析分歧。
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    s = str(value if value is not None else "")
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\r", " ").replace("\n", " ")
    return f'"{s}"'


def render_front_matter(fields: dict) -> str:
    """书级元数据 → YAML front matter（字段顺序由调用方 dict 顺序决定）。

    值为 None 或空字符串的字段省略该行（不写 ""、不写 null）：
    空串喂给 Pandoc 会产出空的 <dc:publisher></dc:publisher>，
    触发 EPUBCheck RSC-005（2026-12-26）。
    """
    lines = ["---"]
    for key, value in fields.items():
        if value is None or (isinstance(value, str) and value == ""):
            continue
        lines.append(f"{key}: {_yaml_scalar(value)}")
    lines.append("---")
    return "\n".join(lines)


def _heading_marker(level: int, front_matter: bool) -> str:
    if front_matter or level == 0:
        return "##"
    if level == 1:
        return "#"
    if level == 2:
        return "##"
    return "###"


def _toc_text(entries: list[dict]) -> str:
    """目录条目 → 显式序号的有序列表（层级用 4 空格缩进）。"""
    counters: dict[int, int] = {}
    lines: list[str] = []
    for item in entries[:_TOC_MAX_ITEMS]:
        depth = max(0, int(item.get("depth") or 0))
        counters[depth] = counters.get(depth, 0) + 1
        for deeper in [d for d in counters if d > depth]:
            counters.pop(deeper, None)  # 回到上层后子层重新编号
        lines.append(f"{'    ' * depth}{counters[depth]}. "
                     f"[{item['title']}](#{item['slug']})")
    if len(entries) > _TOC_MAX_ITEMS:
        lines.append("")
        lines.append(
            f"> 目录条目过多（共 {len(entries)} 条），此处仅列前 {_TOC_MAX_ITEMS} 条；"
            f"其余标题仍带锚点，位于正文。")
    return "\n".join(lines)


def _toc_self_check(toc_text: str, body: str) -> bool:
    """每条目录链接都必须有对应 <a id>；不通过则整段目录不输出。"""
    targets = set(_TOC_LINK_RE.findall(toc_text))
    anchors = set(_ANCHOR_ID_RE.findall(body))
    missing = targets - anchors
    if missing:
        logger.warning("TOC 自检失败：%d 条链接无锚点（示例 %s），不输出目录",
                       len(missing), sorted(missing)[:3])
        return False
    return True


def render_markdown(chapters: list[dict], book_title: str = "",
                    front_matter: dict | None = None) -> str:
    """章 → 出版级 MD。

    - 每章：clean 一次 → 章锚点 ch-NNN → #/##/### 标题 → 章内小节锚点 ch-NNN-MMM
    - 文首：YAML front matter（可选）+ ## 目录（<!-- toc:begin/end --> 包住）
    - 目录来自结构化 chapters + 章内小节，不扫描全文；自检不过则不输出目录段
    """
    entries: list[dict] = []
    parts: list[str] = []
    chapter_levels: list[int] = []
    for ch in chapters:
        level = int(ch.get("level") or 2)
        chapter_levels.append(level)
    min_level = min(chapter_levels) if chapter_levels else 1

    for i, ch in enumerate(chapters):
        cid = f"ch-{i:03d}"
        md = clean_publish_markdown(ch.get("md") or "")
        md, sections = anchor_chapter_sections(md, cid)
        title = (ch.get("title") or book_title or "正文").strip()
        level = int(ch.get("level") or 2)
        front = bool(ch.get("front_matter")) or level == 0
        marker = _heading_marker(level, front)
        marker_level = len(marker)
        block = f'<a id="{cid}"></a>\n\n{marker} {title}\n\n{md}'.strip()
        if block.strip():
            parts.append(block)
        depth = max(0, level - min_level) if not front else 0
        entries.append({"title": title, "slug": cid, "depth": depth})
        for sec in sections:
            sec_depth = depth + max(1, int(sec["level"]) - marker_level)
            entries.append({"title": sec["title"], "slug": sec["slug"],
                            "depth": sec_depth})

    body = "\n\n".join(parts)
    if not body.strip():
        title = book_title or "正文"
        body = f'<a id="ch-000"></a>\n\n## {title}\n\n'
        entries = [{"title": title, "slug": "ch-000", "depth": 0}]

    head: list[str] = []
    if front_matter:
        head.append(render_front_matter(front_matter))
    if entries:
        toc_text = _toc_text(entries)
        if _toc_self_check(toc_text, body):
            head.append("## 目录\n\n<!-- toc:begin -->\n"
                        + toc_text + "\n<!-- toc:end -->\n\n---")
        else:
            head.append("## 目录\n\n<!-- toc:begin -->\n<!-- toc:end -->\n\n---")
    return "\n\n".join(head + [body]).strip() + "\n"


def render_txt(chapters: list[dict], book_title: str = "") -> str:
    """章 → 纯文本：标题行 + 正文（去 markdown 语法），章间空行。

    与 render_markdown 不同：不注入 front matter/锚点/目录（TXT 无导航需求），
    正文用 strip_markdown 去语法（含页码注释）；识别失败页的「⚠️ 识别失败」
    引用块转成普通文本行保留（对读者诚实标注）。输入章 md 须已过
    clean_publish_markdown。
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
