"""
T3 证据收集
负责：给结构恢复 LLM 的前 40 页候选材料（宁滥勿缺，LLM 甄别）。

设计约束（.zcode/plans/v2-refactor-final.md T3）：
- 候选行：短行(≤30字)/MD标题行/含结构词「第X章·节·篇·卷」行，格式 `页码 | 行`，≤400 条
- 目录页判定只用两种强特征（点引线≥2、目录头），旧 6 判据其余全删
- 整段材料 ≤24k 字符
"""

from __future__ import annotations

import re

_MAX_SCAN_PAGES = 40
_MAX_CANDIDATES = 400
_MAX_TOC_PAGE_CHARS = 3000
_MAX_BODY_PARA_CHARS = 500
_MAX_EVIDENCE_CHARS = 24000

# 目录头：容忍 OCR 把「目录」打成「目　录」「## 目」等
_TOC_HEADER_RE = re.compile(r"^#*\s*(?:目\s*录?\s*|CONTENTS)\s*$", re.I)
# 点引线：连续点/省略号/间隔号
_TOC_DOT_RE = re.compile(r"(?:\.{2,}|…{2,}|·{2,})")
# 结构词：第X章/篇/部/卷/回/节/集
_STRUCT_WORD_RE = re.compile(r"第\s*[0-9零一二三四五六七八九十百千〇两]+\s*[章篇部卷回节集]")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+\S")


# 目录条目行：短内容 + 尾部页码（GLM 把印刷目录渲染成无点引线的「章名 页码」）
_TOC_ENTRY_NUM_RE = re.compile(r"[\s\.·…．]?\d{1,4}$")


def is_toc_page_loose(content: str) -> bool:
    """宽松目录页判定：三种强特征。

    ① 目录头（含 OCR 打碎的「## 目」）
    ② 点引线行 ≥2
    ③ 目录续页：整页都是「短条目 + 尾部页码」且没有长正文句——
       GLM 常把印刷目录渲染成无点引线的「章名 页码」行，①②都抓不住，
       不加这条章锚点会落到目录页上（K3 温病学实跑踩过）
    """
    lines = [l.strip() for l in (content or "").splitlines() if l.strip()]
    if not lines:
        return False
    dot_lines = sum(1 for l in lines if _TOC_DOT_RE.search(l))
    has_header = any(_TOC_HEADER_RE.match(l) for l in lines)
    if has_header or dot_lines >= 2:
        return True
    if any(len(l) > 60 for l in lines):
        return False  # 有长正文句，不是目录续页
    entry_lines = sum(1 for l in lines
                      if 2 <= len(l) <= 40 and _TOC_ENTRY_NUM_RE.search(l))
    return entry_lines >= 6 and entry_lines >= len(lines) * 0.6


def collect_candidate_lines(page_blocks, *, max_pages: int = _MAX_SCAN_PAGES) -> tuple[list[str], int]:
    """前 max_pages 页的候选标题行。返回 (行列表, 结构词命中数)。

    - 候选规则：短行(≤30字) / MD 标题行 / 含结构词行
    - 每行带 `页码 | ` 前缀，条目数封顶 _MAX_CANDIDATES
    """
    cands: list[str] = []
    struct_hits = 0
    for pb in page_blocks[:max_pages]:
        if pb.get("is_error"):
            continue
        content = pb.get("content") or ""
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            if len(line) <= 30 or _MD_HEADING_RE.match(line) or _STRUCT_WORD_RE.search(line):
                cands.append(f"{pb.get('page_num')} | {line[:60]}")
                if _STRUCT_WORD_RE.search(line):
                    struct_hits += 1
                if len(cands) >= _MAX_CANDIDATES:
                    return cands, struct_hits
    return cands, struct_hits


def collect_toc_pages(page_blocks, *, max_pages: int = _MAX_SCAN_PAGES) -> tuple[list[int], str]:
    """宽松判定下的目录页：页码列表 + 逐页原文（每页截 3000 字）。"""
    pages: list[int] = []
    parts: list[str] = []
    for pb in page_blocks[:max_pages]:
        if pb.get("is_error"):
            continue
        content = pb.get("content") or ""
        if is_toc_page_loose(content):
            pages.append(pb.get("page_num"))
            parts.append(f"【目录页 第{pb.get('page_num')}页】\n{content[:_MAX_TOC_PAGE_CHARS]}")
    return pages, "\n\n".join(parts)


def collect_body_starts(page_blocks, *, max_pages: int = _MAX_SCAN_PAGES) -> str:
    """前 3 个正文页首段各 500 字（帮 LLM 排除误报）。"""
    parts: list[str] = []
    for pb in page_blocks[:max_pages]:
        if pb.get("is_error"):
            continue
        content = (pb.get("content") or "").strip()
        if not content:
            continue
        if is_toc_page_loose(content):
            continue
        first_para = next((p.strip() for p in content.splitlines() if p.strip()), "")
        parts.append(f"【正文 第{pb.get('page_num')}页首段】\n{first_para[:_MAX_BODY_PARA_CHARS]}")
        if len(parts) >= 3:
            break
    return "\n\n".join(parts)


def expand_toc_page_range(toc_pages: list[int], *, max_gap: int = 2,
                          limit: int = _MAX_SCAN_PAGES) -> list[int]:
    """目录页连续块补齐：两个已确认目录页之间的 ≤max_gap 页空隙整段补上。

    印刷目录是连续块，但 OCR 渲染形态不一（点引线/纯页码/md 标题混杂），
    单页判据总会漏中间几页（K3 温病学：p9-16 的目录漏了 p10/p13，
    章锚点全落到目录上）。只在全书前 limit 页内扩张，避免误吞正文。
    """
    pages = sorted(p for p in set(toc_pages) if isinstance(p, int) and 0 < p <= limit)
    if len(pages) < 2:
        return pages
    out: list[int] = []
    for p in pages:
        if out and 0 < p - out[-1] <= max_gap + 1:
            out.extend(range(out[-1] + 1, p))
        out.append(p)
    return out


def collect_evidence(page_blocks, *, max_pages: int = _MAX_SCAN_PAGES) -> dict:
    """三段材料一次收齐。返回 dict（见模块 docstring 与 T3 数据契约）。"""
    candidates, struct_hits = collect_candidate_lines(page_blocks, max_pages=max_pages)
    toc_pages, toc_text = collect_toc_pages(page_blocks, max_pages=max_pages)
    body_starts = collect_body_starts(page_blocks, max_pages=max_pages)
    # 目录连续块补齐（见 expand_toc_page_range 文档）
    toc_pages = expand_toc_page_range(toc_pages)
    return {
        "candidates": candidates,
        "toc_pages": toc_pages,
        "toc_text": toc_text,
        "body_starts": body_starts,
        "meta": {
            "scan_pages": min(max_pages, len(page_blocks)),
            "candidate_lines": len(candidates),
            "struct_word_count": struct_hits,
            "has_toc_evidence": bool(toc_pages or toc_text.strip()),
        },
    }


def build_evidence_prompt(book_title: str, evidence: dict, *,
                          max_chars: int = _MAX_EVIDENCE_CHARS) -> str:
    """按 T2 User 模板拼装完整 user 消息（含输出要求）。"""
    parts = []
    if evidence["candidates"]:
        parts.append("【候选标题行】\n" + "\n".join(evidence["candidates"]))
    if (evidence.get("toc_text") or "").strip():
        parts.append("【目录页原文】\n" + evidence["toc_text"])
    if (evidence.get("body_starts") or "").strip():
        parts.append("【正文开头】\n" + evidence["body_starts"])
    material = "\n\n".join(parts)
    if len(material) > max_chars:
        material = material[:max_chars] + "\n…（材料超长已截断）"

    n = evidence.get("meta", {}).get("scan_pages", 40)
    return (
        f"书名：《{book_title}》\n"
        f"下面是这本书前 {n} 页的 OCR 材料。格式说明：\n"
        "【候选标题行】页码 | 行内容（已按启发式粗筛，含大量误报，需你甄别）\n"
        "【目录页原文】第 N 页起的内容（可能是印刷目录，条目顺序=章顺序，页码在条目尾部）\n"
        "【正文开头】若干正文页首段（帮你排除误报）\n\n"
        f"材料：\n{material}\n\n"
        '请输出 JSON：\n'
        '{"book_title": "…", "toc_pages": [页码…], '
        '"front_matter_end_hint": 页码或null, "back_matter_start_hint": 页码或null, '
        '"outline": [{"title": "…", "level": 1|2, "page_hint": 页码或null}]}\n\n'
        "注意：目录条目尾部的页码是印刷页码，不要写进 title；outline 按出现顺序排列，"
        "只列卷/章两级（不要节）；无章节结构的书 outline 为空数组。"
    )
