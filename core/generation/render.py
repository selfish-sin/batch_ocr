"""
T6 渲染：MD(TOC) + TXT(纯文本)

设计约束（.zcode/plans/v2-refactor-final.md T6）：
- clean_publish_markdown 是唯一出出口（每章一次，幂等）
- 章标题按 level 转 #/##/###；整本一章时用书名
- EPUB 生成已于 2026-12-10 下线（改由外部 agent 基于 MD 制作精排电子书）
"""

from __future__ import annotations

import logging

from core.text_utils import (
    clean_publish_markdown,
    inject_heading_anchors_and_toc,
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
