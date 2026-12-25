"""
T3 证据收集
负责：给结构恢复 LLM 的前 40 页候选材料（宁滥勿缺，LLM 甄别）。

设计约束（.zcode/plans/v2-refactor-final.md T3）：
- 候选行：短行(≤30字)/MD标题行/含结构词「第X章·节·篇·卷」行，格式 `页码 | 行`，
  ≤400 条；目录页整页原文另段送出，候选行跳过这些页（去重，防 400 条封顶被吃掉）
- 目录页判定只用两种强特征（点引线≥2、目录头），旧 6 判据其余全删
- 整段材料 ≤24k 字符
"""

from __future__ import annotations

import re

from core.text_utils import is_toc_page_loose  # 单点定义在 text_utils（跨页合并保护共用）

__all__ = ["is_toc_page_loose", "collect_candidate_lines",
           "collect_toc_pages", "collect_evidence"]

_MAX_SCAN_PAGES = 40
_MAX_CANDIDATES = 400
_MAX_TOC_PAGE_CHARS = 3000
_MAX_BODY_PARA_CHARS = 500
_MAX_EVIDENCE_CHARS = 24000

# 结构词：第X章/篇/部/卷/回/节/集
_STRUCT_WORD_RE = re.compile(r"第\s*[0-9零一二三四五六七八九十百千〇两]+\s*[章篇部卷回节集]")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+\S")


def collect_candidate_lines(page_blocks, *, max_pages: int = _MAX_SCAN_PAGES,
                            toc_pages=None) -> tuple[list[str], int]:
    """前 max_pages 页的候选标题行。返回 (行列表, 结构词命中数)。

    - 候选规则：短行(≤30字) / MD 标题行 / 含结构词行
    - 每行带 `页码 | ` 前缀，条目数封顶 _MAX_CANDIDATES
    - toc_pages：目录页原文整页送出的页码——这些页的候选行**跳过**（否则与
      【目录页原文】重复：实测针灸学 53%/中药学 69% 的候选额度被目录行吃掉，
      400 条封顶在第 18/21 页就满，正文标题页一条进不去）。结构词计数不受
      影响——no_chapters 合法性核查的证据口径保持原样
    """
    cands: list[str] = []
    struct_hits = 0
    skip_toc = normalize_page_numbers(toc_pages)
    for pb in page_blocks[:max_pages]:
        if pb.get("is_error"):
            continue
        in_toc = pb.get("page_num") in skip_toc
        content = pb.get("content") or ""
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            hit_struct = bool(_STRUCT_WORD_RE.search(line))
            if hit_struct:
                struct_hits += 1
            if in_toc:
                continue
            if len(line) <= 30 or _MD_HEADING_RE.match(line) or hit_struct:
                cands.append(f"{pb.get('page_num')} | {line[:60]}")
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


def _as_page_number(value) -> int | None:
    """把 LLM 结构层给的页码归一化成 int；认不出返回 None。

    结构层 json 里页码偶尔是字符串（``"12"``）或整数值浮点（``12.0``），
    也可能混入 dict 等不可哈希元素，直接 set() 会抛 TypeError。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def normalize_page_numbers(values) -> set[int]:
    """把任意页码集合安全归一为 int 集合，过滤 dict/None/bool/非法字符串。"""
    if not values:
        return set()
    out: set[int] = set()
    for v in values:
        pn = _as_page_number(v)
        if pn is not None:
            out.add(pn)
    return out


def expand_toc_page_range(toc_pages: list[int], *, max_gap: int = 2,
                          limit: int = _MAX_SCAN_PAGES) -> list[int]:
    """目录页连续块补齐：两个已确认目录页之间的 ≤max_gap 页空隙整段补上。

    印刷目录是连续块，但 OCR 渲染形态不一（点引线/纯页码/md 标题混杂），
    单页判据总会漏中间几页（K3 温病学：p9-16 的目录漏了 p10/p13，
    章锚点全落到目录上）。只在全书前 limit 页内扩张，避免误吞正文。
    """
    pages = sorted(p for p in {_as_page_number(v) for v in toc_pages}
                   if p is not None and 0 < p <= limit)
    if len(pages) < 2:
        return pages
    out: list[int] = []
    for p in pages:
        if out and 0 < p - out[-1] <= max_gap + 1:
            out.extend(range(out[-1] + 1, p))
        out.append(p)
    return out


def collect_evidence(page_blocks, *, max_pages: int = _MAX_SCAN_PAGES) -> dict:
    """三段材料一次收齐。返回 dict（见模块 docstring 与 T3 数据契约）。

    先收目录页（整页原文送出），候选行再跳过这些页——去重（见
    collect_candidate_lines docstring）。
    """
    toc_pages, toc_text = collect_toc_pages(page_blocks, max_pages=max_pages)
    candidates, struct_hits = collect_candidate_lines(
        page_blocks, max_pages=max_pages, toc_pages=toc_pages)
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
